import api, { seg } from "@/lib/api";
import type { InviteInfo, MyInvite, Space, User } from "@/types";

/** What a sign-in answers: a token and the person as they act in that space. */
export interface SpaceToken {
  token: string;
  user: User;
}

import { PENDING_INVITE_KEY } from "@/lib/personal-storage";

export { PENDING_INVITE_KEY };

export const spacesApi = {
  list: () => api.get<Space[]>("/auth/spaces").then((r) => r.data),
  switchTo: (firmId: string) => api.post<SpaceToken>("/auth/switch", { firm_id: firmId }).then((r) => r.data),
  leave: (firmId: string) => api.delete(`/auth/spaces/${seg(firmId)}`).then(() => undefined),
  startOwn: () => api.post<SpaceToken>("/auth/spaces/own").then((r) => r.data),
  invite: (token: string) => api.get<InviteInfo>(`/invites/${seg(token)}`).then((r) => r.data),
  acceptInvite: (token: string) => api.post<SpaceToken>(`/invites/${seg(token)}/accept`).then((r) => r.data),
  mine: () => api.get<MyInvite[]>("/invites/mine").then((r) => r.data),
  paused: () => api.get<{ paused_in: string[] }>("/invites/paused").then((r) => r.data.paused_in),
  acceptMine: (id: string) => api.post<SpaceToken>(`/invites/mine/${seg(id)}/accept`).then((r) => r.data),
};

/** "Company" for a space you joined or an own space with other people in it; "Personal" for your own, used alone. */
export function spaceLabel(space: Space): string {
  return space.kind === "own" && space.members <= 1 ? "Personal" : "Company";
}

/** Where to land when the current space is gone: a space you joined first, else your own, else nothing. */
export function pickFallback(spaces: Space[]): Space | null {
  return spaces.find((s) => s.kind === "member") ?? spaces.find((s) => s.kind === "own") ?? null;
}

/** The invite page for a link opened before signing in, or null. Read after sign-in to return to it. */
export function pendingInviteTarget(): string | null {
  try {
    const token = sessionStorage.getItem(PENDING_INVITE_KEY);
    return token ? `/invite?token=${encodeURIComponent(token)}` : null;
  } catch {
    return null;
  }
}
