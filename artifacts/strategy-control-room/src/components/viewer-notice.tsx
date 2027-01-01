import { useClerk } from "@clerk/react";

import type { AuthSession } from "@/lib/api";

/** Why every stop button is missing, and what to do about it. */
export function ViewerNoticeText({ session, onSignOut }: { session: AuthSession; onSignOut?: () => void }) {
  if (session.role !== "viewer") return null;
  const known = session.identity && session.identity !== "anonymous_viewer";
  return <div className="workspace-error" role="alert">
    <strong>You can look, but not press anything.</strong>{" "}
    {known
      ? "This account is not on the list of people who may use the buttons, so Kill Switch, Halt and Resume are hidden."
      : "You are not signed in, so Kill Switch, Halt and Resume are hidden."}
    {" "}If you are the owner, sign out and sign in the way you normally do.
    {onSignOut && <button type="button" onClick={onSignOut}>Sign out</button>}
    {known && <p className="mt-2">Is this your only account? Then add <code>{session.identity}</code> as "admin" to CLERK_ROLE_MAPPINGS in Replit and publish.</p>}
    <p className="mt-2">If trading must stop now, stop the app itself in Replit. Stop-losses already at Alpaca stay there. Selling by hand at Alpaca is not enough: the bot may buy again.</p>
  </div>;
}

export function ViewerNotice({ session }: { session: AuthSession }) {
  const { signOut } = useClerk();
  return <ViewerNoticeText session={session} onSignOut={() => void signOut()} />;
}
