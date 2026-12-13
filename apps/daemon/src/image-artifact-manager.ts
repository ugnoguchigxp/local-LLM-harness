import { ImageImportStore } from "./image-import-store";
import { mkdir, lstat, readFile, realpath, statfs, rename, open } from "node:fs/promises";
import { join, resolve, sep } from "node:path";
import {
  imageArtifactSchema,
  storedImageArtifactMetadataSchema,
  type ImageArtifact,
  type ImageArtifactList,
  type ImageArtifactGeneration,
  type StoredImageArtifactMetadata,
} from "@larm/core";
import {
  GeneratedImageArtifactRetention,
  type GeneratedImagePruneResult,
} from "@larm/backends";
import { ImageGenerationHistoryError, ImageGenerationStore } from "./image-generation-store";

const MAX_METADATA_BYTES = 64 * 1024;

export type ImageArtifactContent = {
  path: string;
  filename: string;
  mimeType: "image/webp" | "image/png";
  bytes: number;
  sha256: string;
};

export class ImageArtifactManager {
  private readonly retention: GeneratedImageArtifactRetention;
  private readonly imports: ImageImportStore;
  private readonly history: ImageGenerationStore;
  private timer?: ReturnType<typeof setInterval>;
  private operationTail: Promise<void> = Promise.resolve();

  constructor(
    readonly artifactRoot: string,
    options: {
      maxBytes?: number;
      targetBytes?: number;
      pruneIntervalMs?: number;
    } = {},
  ) {
    this.history = new ImageGenerationStore(artifactRoot);
    this.retention = new GeneratedImageArtifactRetention({
      artifactRoot,
      maxBytes: options.maxBytes,
      targetBytes: options.targetBytes,
    });
    this.imports = new ImageImportStore(artifactRoot, this.retention);
    const intervalMs = options.pruneIntervalMs ?? 5 * 60 * 1_000;
    if (!Number.isSafeInteger(intervalMs) || intervalMs < 1_000) {
      throw new Error("generated image prune interval is invalid");
    }
    this.timer = setInterval(() => {
      void this.prune().catch((error) => {
        console.warn(`generated image pruning failed: ${error instanceof Error ? error.message : String(error)}`);
      });
    }, intervalMs);
    this.timer.unref?.();
  }

  async initialize(): Promise<GeneratedImagePruneResult> {
    await mkdir(this.artifactRoot, { recursive: true, mode: 0o700 });
    await this.imports.initialize();
    try { return await this.prune(); }
    catch (error) {
      if (!(error instanceof ImageGenerationHistoryError)) throw error;
      console.warn("image generation history unavailable; saved images retained and pruning deferred");
      const stored = await this.retention.list();
      return { removedArtifactIds: [], remainingArtifacts: stored.length,
        remainingBytes: stored.reduce((sum, item) => sum + item.bytes, 0) };
    }
  }

  close(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = undefined;
  }

  async prune(requiredBytes = 0, protectedArtifactIds = new Set<string>()): Promise<GeneratedImagePruneResult> {
    return await this.serialized(async () => {
      await this.history.recoverRemovals(id => this.retention.remove(id));
      return await this.history.withRemoval(
        () => this.retention.prune(requiredBytes, protectedArtifactIds, id => this.history.prepareRemoval(id)),
        (result) => result.removedArtifactIds,
      );
    });
  }

  async list(): Promise<ImageArtifactList> {
    return await this.serialized(async () => {
      const images: ImageArtifact[] = [];
      const storedArtifacts = await this.retention.list();
      for (const stored of storedArtifacts) {
        const metadata = await this.readMetadata(stored.directory, stored.artifactId);
        if (!metadata) continue;
        images.push(this.publicArtifact(metadata));
      }
      return {
        images: images.sort((left, right) => right.createdAt.localeCompare(left.createdAt)),
        totalBytes: storedArtifacts.reduce((total, artifact) => total + artifact.bytes, 0),
        maxBytes: this.retention.maxBytes,
        targetBytes: this.retention.targetBytes,
      };
    });
  }

  async get(artifactId: string): Promise<ImageArtifact | undefined> {
    return await this.serialized(async () => {
      const artifact = (await this.retention.list()).find((candidate) => candidate.artifactId === artifactId);
      if (!artifact) return undefined;
      const metadata = await this.readMetadata(artifact.directory, artifactId);
      return metadata ? this.publicArtifact(metadata) : undefined;
    });
  }

  async content(artifactId: string): Promise<ImageArtifactContent | undefined> {
    return await this.serialized(async () => {
      const artifact = (await this.retention.list()).find((candidate) => candidate.artifactId === artifactId);
      if (!artifact) return undefined;
      const metadata = await this.readMetadata(artifact.directory, artifactId);
      if (!metadata) return undefined;
      const path = join(artifact.directory, metadata.file);
      const info = await lstat(path).catch(() => undefined);
      if (!info?.isFile() || info.isSymbolicLink() || info.size !== metadata.bytes) return undefined;
      const [canonicalRoot, canonicalPath] = await Promise.all([
        realpath(resolve(this.artifactRoot)),
        realpath(path),
      ]);
      if (!canonicalPath.startsWith(`${canonicalRoot}${sep}`)) return undefined;
      return {
        path: canonicalPath,
        filename: metadata.file,
        mimeType: metadata.mimeType,
        bytes: metadata.bytes,
        sha256: metadata.sha256,
      };
    });
  }

  async generation(artifactId: string): Promise<ImageArtifactGeneration | undefined> {
    return this.serialized(async () => {
      const stored = (await this.retention.list()).find((item) => item.artifactId === artifactId);
      if (!stored) return undefined;
      const metadata = await this.readMetadata(stored.directory, artifactId);
      if (!metadata) return undefined;
      const generation = this.history.get(this.publicArtifact(metadata));
      return { artifactId, generation };
    });
  }

  async copyForMesh(artifactId: string): Promise<{ data: Buffer; mimeType: "image/png" | "image/webp" } | undefined> {
    return this.serialized(async () => {
      const item = (await this.retention.list()).find((v) => v.artifactId === artifactId);
      if (!item) return undefined;
      const metadata = await this.readMetadata(item.directory, artifactId);
      if (!metadata || metadata.bytes > 20 * 1024 ** 2 || metadata.width > 4096 || metadata.height > 4096) return undefined;
      const path = join(item.directory, metadata.file);
      const st = await lstat(path);
      if (!st.isFile() || st.isSymbolicLink() || st.size !== metadata.bytes || await realpath(path) !== resolve(path)) return undefined;
      const data = await readFile(path);
      if (data.length !== metadata.bytes || new Bun.CryptoHasher("sha256").update(data).digest("hex") !== metadata.sha256) return undefined;
      return { data, mimeType: metadata.mimeType };
    });
  }

  async delete(artifactId: string): Promise<boolean> {
    return await this.serialized(() => this.history.withRemoval(
      async () => {
        await this.history.prepareRemoval(artifactId);
        return await this.retention.remove(artifactId);
      }, () => [artifactId],
    ));
  }

  /** Import admission never evicts another image to make room. */
  async publishImport(stage: string, metadata: StoredImageArtifactMetadata): Promise<ImageArtifact> {
    return this.serialized(async () => {
      const used = (await this.retention.list()).reduce((sum, item) => sum + item.bytes, 0);
      const reserved = metadata.bytes + 64 * 1024;
      const fs = await statfs(this.artifactRoot);
      if (used + reserved > this.retention.maxBytes || fs.bavail * fs.bsize < reserved + 64 * 1024 ** 2) {
        const { ImageImportError } = await import("@larm/backends");
        throw new ImageImportError("image_storage_full", 507);
      }
      const dir = join(this.artifactRoot, metadata.createdAt.slice(0, 4), metadata.createdAt.slice(5, 7));
      await mkdir(dir, { recursive: true, mode: 0o700 });
      if (await realpath(dir) !== resolve(dir)) throw new Error("unsafe image storage directory");
      await rename(stage, join(dir, metadata.id));
      for (const parentDir of [dir, resolve(dir, ".."), resolve(this.artifactRoot)]) {
        const parent = await open(parentDir, "r"); try { await parent.sync(); } finally { await parent.close(); }
      }
      return this.publicArtifact(metadata);
    });
  }

  async importImage(principal: string, requestId: string, bytes: Buffer, mimeType: string): Promise<ImageArtifact> {
    return await this.serialized(() => this.imports.import(principal, requestId, bytes, mimeType));
  }

  async getImport(principal: string, requestId: string) {
    return await this.serialized(() => this.imports.lookup(principal, requestId));
  }

  private async serialized<T>(operation: () => Promise<T>): Promise<T> {
    const running = this.operationTail.then(operation, operation);
    this.operationTail = running.then(() => undefined, () => undefined);
    return await running;
  }

  private publicArtifact(metadata: StoredImageArtifactMetadata): ImageArtifact {
    const { file: _file, ...publicMetadata } = metadata;
    return imageArtifactSchema.parse({
      ...publicMetadata,
      contentUrl: `/v1/image-artifacts/${encodeURIComponent(metadata.id)}/content`,
    });
  }

  private async readMetadata(
    directory: string,
    expectedArtifactId: string,
  ): Promise<StoredImageArtifactMetadata | undefined> {
    try {
      const path = join(directory, "metadata.json");
      const info = await lstat(path);
      if (!info.isFile() || info.isSymbolicLink() || info.size > MAX_METADATA_BYTES) return undefined;
      const value = storedImageArtifactMetadataSchema.safeParse(JSON.parse(await readFile(path, "utf8")));
      return value.success && value.data.id === expectedArtifactId ? value.data : undefined;
    } catch {
      return undefined;
    }
  }
}
