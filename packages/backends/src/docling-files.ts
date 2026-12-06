/** Private Unix socket only. This adapter has no service manager or lease client. */
export type DoclingFileRequest = {
  method: "GET" | "PUT" | "PATCH" | "COPY" | "DELETE" | "POST"; sid?: string; value?: unknown;
  match?: string; none_match?: string; after?: string; limit?: number;
  resource?: "documents" | "folders" | "library" | "operations";
  namespace?: string; path?: string; recursive?: boolean;
  sort?: "id-asc" | "updated-desc";
};
export interface DoclingFiles {
  execute(request: DoclingFileRequest): Promise<Response>;
}
export class DoclingFileSocket implements DoclingFiles {
  constructor(private readonly socket: string) {
    if (!socket.startsWith("/") || socket.includes("\0")) throw new Error("invalid_docling_socket");
  }
  async execute(request: DoclingFileRequest): Promise<Response> {
    // Deliberately no retries and no consumer abort signal: a disconnected
    // consumer must reconcile the completed publication by ID and digest.
    return fetch("http://localhost/execute", {
      unix: this.socket, method: "POST", redirect: "error",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(request), signal: AbortSignal.timeout(30_000),
    });
  }
}
