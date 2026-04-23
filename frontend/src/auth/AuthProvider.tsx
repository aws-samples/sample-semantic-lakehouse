import {
  createContext,
  useContext,
  useEffect,
  useState,
  useCallback,
  useMemo,
  type ReactNode,
} from 'react';

const IS_DEV = import.meta.env.DEV;

export interface AuthUser {
  email: string | null;
  username: string | null;
  groups: string[];
}

interface AuthContextType {
  isAuthenticated: boolean;
  isLoading: boolean;
  isLoggingOut: boolean;
  token: string | null;
  user: AuthUser | null;
  login: () => void;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthContextType>({
  isAuthenticated: false,
  isLoading: true,
  isLoggingOut: false,
  token: null,
  user: null,
  login: () => {},
  logout: async () => {},
});

export function useAuth() {
  return useContext(AuthContext);
}

// Decode a Cognito ID token's payload (base64url JSON) for display purposes
// only. The API re-validates the signature server-side, so we intentionally
// do not pull in jwt-decode / a crypto lib here — this is read-only UI glue.
function decodeJwtPayload(jwt: string): Record<string, unknown> | null {
  try {
    const parts = jwt.split('.');
    if (parts.length < 2) return null;
    const payload = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = payload + '='.repeat((4 - (payload.length % 4)) % 4);
    const json = atob(padded);
    // Cognito emits non-ASCII claims (e.g. names with accents) as UTF-8 bytes;
    // round-trip through decodeURIComponent/escape to recover them.
    const utf8 = decodeURIComponent(
      json
        .split('')
        .map((c) => '%' + ('00' + c.charCodeAt(0).toString(16)).slice(-2))
        .join(''),
    );
    return JSON.parse(utf8);
  } catch {
    return null;
  }
}

function userFromToken(token: string | null): AuthUser | null {
  if (!token) return null;
  const claims = decodeJwtPayload(token);
  if (!claims) return null;
  const groupsClaim = claims['cognito:groups'];
  const groups = Array.isArray(groupsClaim)
    ? groupsClaim.filter((g): g is string => typeof g === 'string')
    : typeof groupsClaim === 'string'
      ? [groupsClaim]
      : [];
  const email = typeof claims.email === 'string' ? claims.email : null;
  const username =
    typeof claims['cognito:username'] === 'string'
      ? (claims['cognito:username'] as string)
      : typeof claims.username === 'string'
        ? (claims.username as string)
        : null;
  return { email, username, groups };
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [token, setToken] = useState<string | null>(IS_DEV ? 'dev-token' : null);
  const [isLoading, setIsLoading] = useState(!IS_DEV);
  const [isLoggingOut, setIsLoggingOut] = useState(false);

  const checkAuth = useCallback(async () => {
    if (IS_DEV) return;
    try {
      const { fetchAuthSession } = await import('aws-amplify/auth');
      const session = await fetchAuthSession();
      setToken(session.tokens?.idToken?.toString() ?? null);
    } catch {
      setToken(null);
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    checkAuth();
  }, [checkAuth]);

  const login = useCallback(async () => {
    if (IS_DEV) return;
    const { signInWithRedirect } = await import('aws-amplify/auth');
    signInWithRedirect();
  }, []);

  const logout = useCallback(async () => {
    if (IS_DEV) {
      setToken(null);
      return;
    }
    // Flip the "logging out" flag FIRST so ``ProtectedRoute`` does not
    // kick off a new ``signInWithRedirect`` between when we clear the
    // local token and when the browser navigates to Cognito's /logout
    // endpoint. Without this guard, the order is:
    //   1. setToken(null)        → isAuthenticated becomes false
    //   2. React re-renders      → ProtectedRoute's effect runs
    //   3. login()               → signInWithRedirect() fires
    //   4. window.location.assign(logout URL) finally runs
    // Step 3 hits Cognito while its session cookie is still valid, so
    // Cognito silently re-auths and issues fresh tokens. We observed
    // this as a surprise ``/oauth2/token`` request in DevTools.
    setIsLoggingOut(true);

    // Two-step sign-out:
    //   1. ``signOut()`` clears Amplify's local token store (id/access/refresh
    //      tokens in sessionStorage + any in-memory state).
    //   2. Redirect the browser to Cognito's hosted-UI logout endpoint so
    //      the Cognito session cookie is also cleared — otherwise the
    //      subsequent ``signInWithRedirect`` silently re-authenticates
    //      the user with no prompt and it looks like sign-out did nothing.
    try {
      const { signOut } = await import('aws-amplify/auth');
      await signOut();
    } catch {
      // Ignore — we still want to navigate to the logout URL below to
      // clear the server-side session.
    }
    setToken(null);

    const domain = import.meta.env.VITE_COGNITO_DOMAIN;
    const clientId = import.meta.env.VITE_COGNITO_APP_CLIENT_ID;
    const logoutRedirect =
      import.meta.env.VITE_COGNITO_REDIRECT_URI || window.location.origin;
    if (domain && clientId) {
      const url = new URL(`https://${domain}/logout`);
      url.searchParams.set('client_id', clientId);
      url.searchParams.set('logout_uri', logoutRedirect);
      window.location.assign(url.toString());
    } else {
      // Fall back to a page reload so ``ProtectedRoute`` re-renders with
      // ``isAuthenticated=false`` and kicks the user back to sign-in.
      window.location.assign(logoutRedirect);
    }
  }, []);

  const user = useMemo<AuthUser | null>(() => {
    if (IS_DEV) {
      return { email: 'dev@localhost', username: 'dev', groups: ['admin'] };
    }
    return userFromToken(token);
  }, [token]);

  return (
    <AuthContext.Provider
      value={{
        isAuthenticated: IS_DEV || !!token,
        isLoading,
        isLoggingOut,
        token,
        user,
        login,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}
