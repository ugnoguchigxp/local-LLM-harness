import { Database } from "bun:sqlite";
import { lstatSync } from "node:fs";
import { lstat, mkdir, readdir, realpath, rm } from "node:fs/promises";
import { join } from "node:path";
import { imageGenerationRecordSchema, type ImageArtifact, type ImageGenerationRecord } from "@larm/core";
import { durableJson, syncDirectory } from "./mesh-store";

const safeId = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/;

export class ImageGenerationHistoryError extends Error {
  constructor() { super("image generation history is unavailable"); }
}

/** Shared with the native worker; image bytes and legacy metadata remain on disk. */
export class ImageGenerationStore {
  private readonly path: string;
  private readonly removals: string;
  constructor(private readonly root: string) {
    this.path = join(root, "generation.sqlite3");
    this.removals = join(root, ".generation-removals");
  }

  async prepareRemoval(id: string): Promise<void> {
    if (!safeId.test(id)) throw new ImageGenerationHistoryError();
    await mkdir(this.removals, { recursive: true, mode: 0o700 });
    if (await realpath(this.removals) !== this.removals) throw new ImageGenerationHistoryError();
    await syncDirectory(this.root);
    await durableJson(join(this.removals, `${id}.json`), { id });
  }

  async recoverRemovals(remove: (id: string) => Promise<unknown>): Promise<void> {
    const directory = await lstat(this.removals).catch(error => {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      return undefined;
    });
    if (!directory) return;
    if (!directory.isDirectory() || await realpath(this.removals) !== this.removals) throw new ImageGenerationHistoryError();
    const markers = (await readdir(this.removals, { withFileTypes: true }))
      .filter(entry => entry.isFile() && entry.name.endsWith(".json") && safeId.test(entry.name.slice(0, -5)));
    for (const { name } of markers) {
      const id = name.slice(0, -5);
      await this.withRemoval(() => remove(id), () => [id]);
    }
  }

  private async finishRemovals(ids: readonly string[]): Promise<void> {
    if (!ids.length) return;
    if (!lstatSync(this.removals, { throwIfNoEntry: false })) return;
    if (await realpath(this.removals) !== this.removals) throw new ImageGenerationHistoryError();
    for (const id of ids) {
      if (!safeId.test(id)) throw new ImageGenerationHistoryError();
      await rm(join(this.removals, `${id}.json`), { force: true });
    }
    await syncDirectory(this.removals);
  }

  private open(writable: boolean): Database | undefined {
    let db: Database | undefined;
    try {
      for (const path of [this.path, `${this.path}-wal`, `${this.path}-shm`, `${this.path}-journal`]) {
        const info = lstatSync(path, { throwIfNoEntry: false });
        if (info && (!info.isFile() || info.isSymbolicLink())) throw new ImageGenerationHistoryError();
      }
      if (!lstatSync(this.path, { throwIfNoEntry: false })) return undefined;
      db = new Database(this.path, { readonly: !writable, create: false, strict: true });
      db.exec("PRAGMA busy_timeout=5000");
      if (db.query<{ user_version: number }, []>("PRAGMA user_version").get()?.user_version !== 1) {
        throw new ImageGenerationHistoryError();
      }
      if (writable) db.exec("PRAGMA secure_delete=ON; PRAGMA synchronous=FULL");
      return db;
    } catch {
      db?.close();
      throw new ImageGenerationHistoryError();
    }
  }

  get(artifact: ImageArtifact): ImageGenerationRecord | null {
    const db = this.open(false);
    if (!db) return null;
    try {
      const row = db.query<{ record_json: string }, [string]>(
        "SELECT record_json FROM image_generations WHERE artifact_id=?",
      ).get(artifact.id);
      if (!row) return null;
      if (Buffer.byteLength(row.record_json) > 128 * 1024) throw new ImageGenerationHistoryError();
      const record = imageGenerationRecordSchema.parse(JSON.parse(row.record_json));
      if (record.artifactId !== artifact.id || record.artifactSha256 !== artifact.sha256
        || record.createdAt !== artifact.createdAt || record.model !== artifact.model
        || record.modelRevision !== artifact.modelRevision || record.inference.seed !== artifact.seed
        || record.inference.steps !== artifact.steps) throw new ImageGenerationHistoryError();
      return record;
    } catch {
      throw new ImageGenerationHistoryError();
    } finally { db.close(); }
  }

  /** Obtain the DB write lock before removing files, so a broken DB cannot silently retain their prompts. */
  async withRemoval<T>(operation: () => Promise<T>, removedIds: (result: T) => readonly string[]): Promise<T> {
    const db = this.open(true);
    if (!db) {
      const result = await operation();
      // A first worker may have created the journal while the filesystem operation was in flight.
      if (removedIds(result).length && lstatSync(this.path, { throwIfNoEntry: false })) {
        await this.withRemoval(async () => result, removedIds);
      } else {
        await this.finishRemovals(removedIds(result));
      }
      return result;
    }
    let began = false;
    let operationCompleted = false;
    try {
      db.exec("BEGIN IMMEDIATE");
      began = true;
      const result = await operation();
      operationCompleted = true;
      const remove = db.query("DELETE FROM image_generations WHERE artifact_id=?");
      const ids = removedIds(result);
      for (const id of ids) remove.run(id);
      db.exec("COMMIT");
      await this.finishRemovals(ids);
      return result;
    } catch (error) {
      try { db.exec("ROLLBACK"); } catch { /* BEGIN or COMMIT may have failed. */ }
      if (began && !operationCompleted) throw error;
      if (error instanceof ImageGenerationHistoryError) throw error;
      throw new ImageGenerationHistoryError();
    } finally { db.close(); }
  }
}
