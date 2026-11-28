import { afterEach, describe, expect, it, vi } from "vitest";
import { newIdempotencyKey } from "./idempotency";

describe("newIdempotencyKey", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("gera chaves diferentes, no tamanho que o contrato aceita (8 a 128)", () => {
    const keys = new Set(Array.from({ length: 50 }, () => newIdempotencyKey()));
    expect(keys.size).toBe(50);
    for (const key of keys) {
      expect(key.length).toBeGreaterThanOrEqual(8);
      expect(key.length).toBeLessThanOrEqual(128);
    }
  });

  it("sem randomUUID (página aberta em http por IP) usa getRandomValues", () => {
    const getRandomValues = vi.fn((bytes: Uint8Array) => {
      bytes.forEach((_, index) => {
        bytes[index] = index * 16 + 1;
      });
      return bytes;
    });
    vi.stubGlobal("crypto", { getRandomValues });
    expect(newIdempotencyKey()).toBe("0111213141516171" + "8191a1b1c1d1e1f1");
    expect(getRandomValues).toHaveBeenCalledTimes(1);
  });
});
