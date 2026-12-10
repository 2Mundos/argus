/** The NanoClaw deprecation notice. The text comes from the API (the shared
 * definition in argus_core.fleet), so every surface says the same thing. It never
 * blocks anything and disappears once the pool or setting no longer uses NanoClaw. */
export function DeprecationNotice({ message }: { message: string | null | undefined }) {
  if (!message) return null;
  return (
    <p className="notice small" role="note">
      <span className="badge agent-lost">deprecated</span> {message}
    </p>
  );
}
