import { Database } from "bun:sqlite";
import { lstatSync } from "node:fs";
import { join } from "node:path";
import { imageGenerationRecordSchema, type ImageArtifact, type ImageGenerationRecord } from "@larm/core";

export class ImageGenerationHistoryError extends Error {
  constructor() { super("image generation history is unavailable"); }
}

/** Shared with the native worker; image bytes and legacy metadata remain on disk. */
export class ImageGenerationStore {
  private readonly path: string;
  constructor(root: string) { this.path = join(root, "generation.sqlite3"); }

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
      for (const id of removedIds(result)) remove.run(id);
      db.exec("COMMIT");
      return result;
    } catch (error) {
      try { db.exec("ROLLBACK"); } catch { /* BEGIN or COMMIT may have failed. */ }
      if (began && !operationCompleted) throw error;
      if (error instanceof ImageGenerationHistoryError) throw error;
      throw new ImageGenerationHistoryError();
    } finally { db.close(); }
  }
}
