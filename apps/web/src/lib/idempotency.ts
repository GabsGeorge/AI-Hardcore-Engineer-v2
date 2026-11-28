/**
 * A key for one turn, sent as `Idempotency-Key` on every attempt of that turn. `randomUUID`
 * only exists in secure contexts (https or localhost); the demo can be opened over plain http
 * by IP, where `getRandomValues` still works.
 */
export function newIdempotencyKey(): string {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}
