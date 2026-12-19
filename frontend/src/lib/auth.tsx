"use client";

import { createContext, useContext, useEffect, useRef, useState, ReactNode } from "react";
import api, { AUTH_EXPIRED, SPACE_GONE, TOKEN_KEY } from "@/lib/api";
import { pickFallback, spacesApi } from "@/lib/spaces";
import type { User } from "@/types";
import { HOMEPAGE } from "@/lib/roles";
import { PENDING_INVITE_KEY, clearPersonalStorage } from "@/lib/personal-storage";

interface AuthState {
  user: User | null;
  token: string | null;
  loading: boolean;
  /** acceptPrivacy: the person ticked the terms + privacy policy box (needed to create an account or after either changes). */
  googleLogin: (credential: string, acceptPrivacy?: boolean) => Promise<User>;
  /** Development-only sign-in; no email signs in as the platform admin. */
  devLogin: (email?: string) => Promise<User>;
  /** Any sign-in route that answers {token, user}: email + password, an emailed verify / reset link. */
  signInWith: (path: string, body: object) => Promise<User>;
  logout: () => void;
  /** Act in another space: stores its token, then reloads into /accounting so no page keeps the old firm's data. */
  switchSpace: (firmId: string) => Promise<void>;
  /** Adopt a token answered by joining or starting a space (accepting an invite), then reload into it. */
  enterSpace: (token: string) => void;
  updateNickname: (nickname: string | null) => Promise<User>;
  /** Set your own profile picture (JPG / PNG under 5 MB; the server shrinks it). */
  uploadAvatar: (file: File) => Promise<User>;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const recovering = useRef(false);

  // The space this sign-in acts in was removed or turned off: move to another space, or sign out.
  const recover = async () => {
    if (recovering.current) return;
    recovering.current = true;
    try {
      const next = pickFallback(await spacesApi.list());
      if (!next) throw new Error("no spaces");
      await switchSpace(next.firm_id);
    } catch {
      logout();
    }
  };

  useEffect(() => {
    const onExpired = () => {
      clearPersonalStorage();
      setUser(null);
      setToken(null);
    };
    window.addEventListener(AUTH_EXPIRED, onExpired);
    const onSpaceGone = () => {
      void recover();
    };
    window.addEventListener(SPACE_GONE, onSpaceGone);
    const stored = sessionStorage.getItem(TOKEN_KEY);
    if (stored) {
      setToken(stored);
      let gone = false;
      api
        .get("/auth/me")
        .then((res) => setUser(res.data))
        .catch((e) => {
          // A gone space keeps the token: the recovery above signs in to another space with it.
          if (e?.response?.status === 403 && e.response.data?.detail?.code === "space_gone") {
            gone = true;
            return;
          }
          sessionStorage.removeItem(TOKEN_KEY);
          setToken(null);
        })
        .finally(() => {
          if (!gone) setLoading(false);
        });
    } else {
      setLoading(false);
    }
    return () => {
      window.removeEventListener(AUTH_EXPIRED, onExpired);
      window.removeEventListener(SPACE_GONE, onSpaceGone);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once; recover only uses refs and stable helpers
  }, []);

  const googleLogin = async (credential: string, acceptPrivacy = false): Promise<User> => {
    const res = await api.post("/auth/google", { credential, accept_privacy: acceptPrivacy });
    sessionStorage.setItem(TOKEN_KEY, res.data.token);
    setToken(res.data.token);
    setUser(res.data.user);
    return res.data.user;
  };

  const devLogin = async (email?: string): Promise<User> => {
    const res = await api.post("/auth/dev-login", email ? { email } : {});
    sessionStorage.setItem(TOKEN_KEY, res.data.token);
    setToken(res.data.token);
    setUser(res.data.user);
    return res.data.user;
  };

  const signInWith = async (path: string, body: object): Promise<User> => {
    const res = await api.post(path, body);
    sessionStorage.setItem(TOKEN_KEY, res.data.token);
    setToken(res.data.token);
    setUser(res.data.user);
    return res.data.user;
  };

  const logout = () => {
    sessionStorage.removeItem(TOKEN_KEY);
    clearPersonalStorage();
    setToken(null);
    setUser(null);
    window.location.href = HOMEPAGE;
  };

  const enterSpace = (newToken: string) => {
    sessionStorage.setItem(TOKEN_KEY, newToken);
    sessionStorage.removeItem(PENDING_INVITE_KEY);
    window.location.assign("/accounting");
  };

  const switchSpace = async (firmId: string): Promise<void> => {
    const res = await spacesApi.switchTo(firmId);
    enterSpace(res.token);
  };

  const updateNickname = async (nickname: string | null): Promise<User> => {
    const res = await api.patch<User>("/auth/me", { nickname });
    setUser(res.data);
    return res.data;
  };

  const uploadAvatar = async (file: File): Promise<User> => {
    const form = new FormData();
    form.append("file", file);
    const res = await api.put<User>("/auth/me/avatar", form, { headers: { "Content-Type": "multipart/form-data" } });
    setUser(res.data);
    return res.data;
  };

  return (
    <AuthContext.Provider value={{ user, token, loading, googleLogin, devLogin, signInWith, logout, switchSpace, enterSpace, updateNickname, uploadAvatar }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
