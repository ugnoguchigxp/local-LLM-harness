import { expect, test } from "bun:test";
import { OnDemandBusyError, OnDemandExecution } from "./on-demand-execution";

test("exclusive execution cannot overlap active requests or pending external work", () => {
  const gate = new OnDemandExecution(); const finish = gate.enter();
  expect(() => gate.exclusive()).toThrow(OnDemandBusyError); finish(); finish();
  let busy = true; gate.addBusyCheck(() => busy);
  expect(() => gate.exclusive()).toThrow(OnDemandBusyError); busy = false;
  const release = gate.exclusive();
  expect(() => gate.enter()).toThrow(OnDemandBusyError);
  expect(() => gate.exclusive()).toThrow(OnDemandBusyError);
  release(); release(); expect(() => gate.enter()()).not.toThrow();
});
test("unconfirmed shutdown fails closed even when the owner releases", () => {
  const gate = new OnDemandExecution(), release = gate.exclusive(); gate.quarantine(); release();
  expect(gate.snapshot()).toMatchObject({ exclusive: true, quarantined: true });
  expect(() => gate.enter()).toThrow(OnDemandBusyError);
});
