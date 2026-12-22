import { clearPageWords } from "@/lib/page-words";

/** Browser copies of one person's work (Casper chats, typed quick picks). Dropped on sign-out and when the
 * session expires, so the next person to sign in on this browser never sees them. */
/** An invite link opened while signed out; kept so the person returns to it after signing in. */
export const PENDING_INVITE_KEY = "aa_pending_invite";

const PREFIXES = ["aa:assistant:messages", "aa:quick:", "aa:plans:then"];

/** Pass an owned field key to quick-picks; never adopt phrases saved before user namespacing. */
export function quickPickKind(userId: string, kind: string): string {
  try {
    localStorage.removeItem(`aa:quick:${kind}`);
  } catch {
    // Storage is optional.
  }
  return `${userId}:${kind}`;
}

export function clearPersonalStorage(): void {
  clearPageWords();   // field boxes: the words read off each opened page (memory + IndexedDB)
  for (const store of [sessionStorage, localStorage]) {
    try {
      for (let i = store.length - 1; i >= 0; i--) {
        const key = store.key(i);
        if (key && PREFIXES.some((p) => key.startsWith(p))) store.removeItem(key);
      }
      store.removeItem(PENDING_INVITE_KEY);
    } catch {
      // storage blocked: nothing was kept either
    }
  }
}
