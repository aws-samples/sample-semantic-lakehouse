import { useEffect, type ReactNode } from 'react';
import Box from '@cloudscape-design/components/box';
import Spinner from '@cloudscape-design/components/spinner';
import { useAuth } from './AuthProvider';

export function ProtectedRoute({ children }: { children: ReactNode }) {
  const { isAuthenticated, isLoading, isLoggingOut, login } = useAuth();

  // Trigger the hosted-UI redirect as an effect (not inline in render) so
  // it fires exactly once per transition to unauthenticated. Calling a
  // side-effectful redirect from the render body would re-run on every
  // re-render while ``isAuthenticated`` stays false — in React Strict
  // Mode that double-invokes ``signInWithRedirect`` before the first one
  // navigates away, which Amplify handles as a no-op but leaves the UI
  // stuck on the spinner.
  //
  // The ``isLoggingOut`` guard is critical: during logout we briefly hit
  // ``isAuthenticated=false`` after clearing the local token but BEFORE
  // ``window.location.assign(cognitoLogoutUrl)`` navigates. Without the
  // guard we'd race-fire ``signInWithRedirect`` against Cognito's still-
  // valid session cookie, which silently re-authenticates the user and
  // defeats the whole sign-out.
  useEffect(() => {
    if (!isLoading && !isAuthenticated && !isLoggingOut) {
      login();
    }
  }, [isLoading, isAuthenticated, isLoggingOut, login]);

  if (isLoading) {
    return (
      <Box textAlign="center" padding={{ top: 'xxxl' }}>
        <Spinner size="large" />
        <Box variant="p" margin={{ top: 's' }}>Loading...</Box>
      </Box>
    );
  }

  if (isLoggingOut) {
    return (
      <Box textAlign="center" padding={{ top: 'xxxl' }}>
        <Spinner size="large" />
        <Box variant="p" margin={{ top: 's' }}>Signing out...</Box>
      </Box>
    );
  }

  if (!isAuthenticated) {
    return (
      <Box textAlign="center" padding={{ top: 'xxxl' }}>
        <Spinner size="large" />
        <Box variant="p" margin={{ top: 's' }}>Redirecting to login...</Box>
      </Box>
    );
  }

  return <>{children}</>;
}
