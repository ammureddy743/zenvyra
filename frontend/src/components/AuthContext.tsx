"use client";

import React, { createContext, useContext, useEffect, useState } from "react";
import { getSupabaseClient, isSupabaseConfigured } from "@/lib/supabase";

export interface AuthUser {
  id: string;
  email: string;
  name?: string;
}

interface AuthResult {
  error: string | null;
  message?: string;
}

interface AuthContextValue {
  user: AuthUser | null;
  loading: boolean;
  isSupabaseReady: boolean;
  signInWithEmail: (email: string, password: string) => Promise<AuthResult>;
  signUpWithEmail: (email: string, password: string, fullName?: string) => Promise<AuthResult>;
  signInWithGoogle: () => Promise<AuthResult>;
  signOut: () => Promise<void>;
}

const LOCAL_USER_KEY = "zenvyra-local-user";
const LOCAL_ACCOUNTS_KEY = "zenvyra-local-accounts";
const API_BASE =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://localhost:8000";

function reportLoginEvent(
  email: string,
  eventType: "login" | "signup",
  status: "allowed" | "blocked" | "error",
  message: string
) {
  fetch(`${API_BASE}/api/v1/admin/login-event`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, event_type: eventType, status, message }),
  }).catch(() => {});
}

const AuthContext = createContext<AuthContextValue>({
  user: null,
  loading: false,
  isSupabaseReady: false,
  signInWithEmail: async () => ({ error: null }),
  signUpWithEmail: async () => ({ error: null }),
  signInWithGoogle: async () => ({ error: null }),
  signOut: async () => {},
});

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const supabase = getSupabaseClient();
    if (supabase) {
      const initSupabaseAuth = async () => {
        try {
          const url = new URL(window.location.href);
          const code = url.searchParams.get("code");
          if (code) {
            await supabase.auth.exchangeCodeForSession(code);
            url.searchParams.delete("code");
            window.history.replaceState({}, "", url.pathname + url.search + url.hash);
          }

          const { data } = await supabase.auth.getSession();
          const sessionUser = data.session?.user;
          if (sessionUser?.email) {
            setUser({
              id: sessionUser.id,
              email: sessionUser.email,
              name: sessionUser.user_metadata?.full_name,
            });
          }
        } finally {
          setLoading(false);
        }
      };

      initSupabaseAuth();

      const {
        data: { subscription },
      } = supabase.auth.onAuthStateChange((_event, session) => {
        if (session?.user?.email) {
          setUser({
            id: session.user.id,
            email: session.user.email,
            name: session.user.user_metadata?.full_name,
          });
        } else {
          setUser(null);
        }
      });

      return () => subscription.unsubscribe();
    }

    // Local fallback when Supabase env vars are not configured yet
    try {
      const saved = localStorage.getItem(LOCAL_USER_KEY);
      if (saved) setUser(JSON.parse(saved) as AuthUser);
    } catch {
      // ignore storage errors
    }
    setLoading(false);
  }, []);

  const signInWithEmail = async (email: string, password: string): Promise<AuthResult> => {
    const cleanEmail = email.trim().toLowerCase();
    if (!cleanEmail || !cleanEmail.includes("@")) {
      return { error: "Please enter a valid email address." };
    }
    if (password.length < 6) {
      return { error: "Password must be at least 6 characters." };
    }

    const supabase = getSupabaseClient();
    if (supabase) {
      const { error } = await supabase.auth.signInWithPassword({
        email: cleanEmail,
        password,
      });
      if (error) {
        reportLoginEvent(cleanEmail, "login", "error", error.message);
        return { error: error.message };
      }
      reportLoginEvent(cleanEmail, "login", "allowed", "Signed in via Supabase.");
      return { error: null };
    }

    try {
      const res = await fetch(`${API_BASE}/api/v1/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: cleanEmail, password }),
      });
      const payload = (await res.json().catch(() => null)) as
        | { user?: AuthUser; detail?: string }
        | null;
      if (!res.ok) {
        return { error: payload?.detail || "Invalid email or password." };
      }
      if (payload?.user) {
        localStorage.setItem(LOCAL_USER_KEY, JSON.stringify(payload.user));
        setUser(payload.user);
        return { error: null };
      }
    } catch {
      // Fallback to browser storage only if backend is unreachable
    }

    try {
      const accounts = JSON.parse(
        localStorage.getItem(LOCAL_ACCOUNTS_KEY) || "{}"
      ) as Record<string, { password: string; name?: string }>;
      const existing = accounts[cleanEmail];
      if (existing && existing.password !== password) {
        reportLoginEvent(cleanEmail, "login", "error", "Incorrect password for this email.");
        return { error: "Incorrect password for this email." };
      }
      if (!existing) {
        const checkRes = await fetch(`${API_BASE}/api/v1/auth/check-one-time-email`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ email: cleanEmail }),
        }).catch(() => null);
        if (checkRes && checkRes.ok) {
          const checkJson = (await checkRes.json()) as { allowed: boolean; detail?: string };
          if (!checkJson.allowed) {
            return {
              error:
                checkJson.detail ||
                "This Gmail has already been used. Each Gmail can only be used one time.",
            };
          }
        }
        accounts[cleanEmail] = { password, name: cleanEmail.split("@")[0] };
        localStorage.setItem(LOCAL_ACCOUNTS_KEY, JSON.stringify(accounts));
      } else {
        reportLoginEvent(cleanEmail, "login", "allowed", "Signed in.");
      }
      const nextUser: AuthUser = {
        id: cleanEmail,
        email: cleanEmail,
        name: existing?.name || cleanEmail.split("@")[0],
      };
      localStorage.setItem(LOCAL_USER_KEY, JSON.stringify(nextUser));
      setUser(nextUser);
      return { error: null };
    } catch {
      reportLoginEvent(cleanEmail, "login", "error", "Browser storage error during login.");
      return { error: "Unable to sign in in this browser." };
    }
  };

  const signUpWithEmail = async (
    email: string,
    password: string,
    fullName?: string
  ): Promise<AuthResult> => {
    const cleanEmail = email.trim().toLowerCase();
    if (!cleanEmail || !cleanEmail.includes("@")) {
      return { error: "Please enter a valid email address." };
    }
    if (password.length < 6) {
      return { error: "Password must be at least 6 characters." };
    }

    // Register on backend (enforces one-time Gmail rule and persists user)
    try {
      const res = await fetch(`${API_BASE}/api/v1/auth/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: cleanEmail,
          password,
          full_name: fullName?.trim() || "",
        }),
      });
      const payload = (await res.json().catch(() => null)) as
        | { user?: AuthUser; detail?: string }
        | null;
      if (!res.ok) {
        return {
          error:
            payload?.detail ||
            "This Gmail has already been used. Each Gmail can only be used one time.",
        };
      }
      if (payload?.user) {
        localStorage.setItem(LOCAL_USER_KEY, JSON.stringify(payload.user));
        setUser(payload.user);
        return { error: null };
      }
    } catch {
      // Fallback if backend offline
    }

    const supabase = getSupabaseClient();
    if (supabase) {
      const { data, error } = await supabase.auth.signUp({
        email: cleanEmail,
        password,
        options: {
          data: { full_name: fullName?.trim() || cleanEmail.split("@")[0] },
        },
      });
      if (error) {
        reportLoginEvent(cleanEmail, "signup", "error", error.message);
        return { error: error.message };
      }
      if (!data.session) {
        return {
          error: null,
          message: "Check your email inbox to confirm your account.",
        };
      }
      return { error: null };
    }

    try {
      const res = await fetch(`${API_BASE}/api/v1/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: cleanEmail, password }),
      });
      const payload = (await res.json().catch(() => null)) as
        | { user?: AuthUser; detail?: string }
        | null;
      if (!res.ok) {
        return { error: payload?.detail || "Invalid email or password." };
      }
      if (payload?.user) {
        localStorage.setItem(LOCAL_USER_KEY, JSON.stringify(payload.user));
        setUser(payload.user);
        return { error: null };
      }
    } catch {
      // Fallback to browser storage only if backend is unreachable
    }

    try {
      const accounts = JSON.parse(
        localStorage.getItem(LOCAL_ACCOUNTS_KEY) || "{}"
      ) as Record<string, { password: string; name?: string }>;
      if (accounts[cleanEmail]) {
        reportLoginEvent(
          cleanEmail,
          "signup",
          "blocked",
          "Duplicate Gmail blocked (one-time use only)."
        );
        return {
          error:
            "This Gmail has already been used. Each Gmail can only be registered one time.",
        };
      }
      const name = fullName?.trim() || cleanEmail.split("@")[0];
      accounts[cleanEmail] = { password, name };
      localStorage.setItem(LOCAL_ACCOUNTS_KEY, JSON.stringify(accounts));
      const nextUser: AuthUser = { id: cleanEmail, email: cleanEmail, name };
      localStorage.setItem(LOCAL_USER_KEY, JSON.stringify(nextUser));
      setUser(nextUser);
      return { error: null };
    } catch {
      return { error: "Unable to create account in this browser." };
    }
  };

  const signInWithGoogle = async (): Promise<AuthResult> => {
    const supabase = getSupabaseClient();
    if (!supabase) {
      return {
        error:
          "Google login requires Supabase keys (NEXT_PUBLIC_SUPABASE_URL & NEXT_PUBLIC_SUPABASE_ANON_KEY). Use email login above or configure Supabase.",
      };
    }
    const { error } = await supabase.auth.signInWithOAuth({
      provider: "google",
      options: { redirectTo: window.location.origin },
    });
    if (error) return { error: error.message };
    return { error: null };
  };

  const signOut = async () => {
    const supabase = getSupabaseClient();
    if (supabase) {
      await supabase.auth.signOut();
    }
    try {
      localStorage.removeItem(LOCAL_USER_KEY);
    } catch {
      // ignore
    }
    setUser(null);
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        isSupabaseReady: isSupabaseConfigured,
        signInWithEmail,
        signUpWithEmail,
        signInWithGoogle,
        signOut,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}
