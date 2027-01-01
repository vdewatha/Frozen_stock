const allowedRoles = new Set(["viewer", "researcher", "operator", "admin"]);

/**
 * Who may press which buttons, from the CLERK_ROLE_MAPPINGS setting. Anyone
 * not named is a viewer. `problem` says in words why nobody can use the stop
 * buttons, or that a line was ignored; it never holds an account id.
 */
export function readRoleMappings(raw: string | undefined): { mappings: Record<string, string>; problem?: string } {
  const mappings: Record<string, string> = {};
  if (!raw?.trim()) return { mappings, problem: "CLERK_ROLE_MAPPINGS is not set: no account is an administrator" };
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { mappings, problem: "CLERK_ROLE_MAPPINGS is not valid JSON: no account is an administrator" };
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { mappings, problem: "CLERK_ROLE_MAPPINGS is not a list of accounts and roles: no account is an administrator" };
  }
  let ignored = 0;
  for (const [subject, role] of Object.entries(parsed)) {
    if (subject.trim() && typeof role === "string" && allowedRoles.has(role)) mappings[subject] = role;
    else ignored += 1;
  }
  const notes = [
    ...(Object.values(mappings).includes("admin") ? [] : ["no account is an administrator"]),
    ...(ignored ? [`${ignored} line(s) ignored: the role must be viewer, researcher, operator or admin`] : []),
  ];
  return notes.length ? { mappings, problem: `CLERK_ROLE_MAPPINGS: ${notes.join("; ")}` } : { mappings };
}
