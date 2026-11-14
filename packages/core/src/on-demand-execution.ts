export class OnDemandBusyError extends Error {
  readonly code = "on_demand_busy";
  constructor() { super("exclusive video generation or other on-demand work owns the node"); }
}

/** Execution exclusion is separate from measured-memory admission; it reserves no bytes. */
export class OnDemandExecution {
  private readers = 0;
  private owner?: symbol;
  private faulted = false;
  private checks: (() => boolean)[] = [];
  addBusyCheck(check: () => boolean): void { this.checks.push(check); }
  check(): void { if (this.owner || this.faulted) throw new OnDemandBusyError(); }
  enter(): () => void {
    this.check(); this.readers++;
    let done = false;
    return () => { if (!done) { done = true; this.readers--; } };
  }
  exclusive(): () => void {
    this.check();
    if (this.readers || this.checks.some(check => check())) throw new OnDemandBusyError();
    const owner = Symbol(); this.owner = owner;
    return () => { if (this.owner === owner && !this.faulted) this.owner = undefined; };
  }
  quarantine(): void { this.faulted = true; }
  snapshot() { return { exclusive: this.owner !== undefined, activeRequests: this.readers, quarantined: this.faulted }; }
}
