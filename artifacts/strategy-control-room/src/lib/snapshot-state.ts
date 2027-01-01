/** A clock time for something from today; the date as well when it is older. */
export function asOf(at: string, now: Date = new Date()): string {
  const when = new Date(at);
  return when.toDateString() === now.toDateString()
    ? when.toLocaleTimeString()
    : when.toLocaleString(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

/**
 * The status line above a panel's figures. A failed refresh replaces "Updated ..." with the error while the old
 * figures stay on screen, so their time is added back.
 */
export function statusLine(status: string, shownFrom: string | null | undefined, now?: Date): string {
  return !shownFrom || status.startsWith("Updated ") ? status : `${status} · figures from ${asOf(shownFrom, now)}`;
}

/** Only the newest request may fill the panel: a slow answer for the last filter must not land under this one. */
export function latestOnly() {
  let newest = 0;
  return () => {
    const mine = ++newest;
    return () => mine === newest;
  };
}
