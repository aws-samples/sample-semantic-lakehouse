import { useCallback, useEffect, useState } from 'react';
import { Outlet, useNavigate, useLocation } from 'react-router-dom';
import TopNavigation from '@cloudscape-design/components/top-navigation';
import AppLayout from '@cloudscape-design/components/app-layout';
import SideNavigation, { type SideNavigationProps } from '@cloudscape-design/components/side-navigation';
import { applyMode, Mode } from '@cloudscape-design/global-styles';
import { useAuth } from '../auth/AuthProvider';

const NAV_ITEMS: SideNavigationProps.Item[] = [
  { type: 'link', text: 'Ontology Graph', href: '/' },
  { type: 'link', text: 'NLP Query', href: '/nlp-query' },
  { type: 'link', text: 'Semantic Query', href: '/semantic-query' },
  { type: 'divider' },
  {
    type: 'section',
    text: 'Resources',
    items: [
      { type: 'link', text: 'Documentation', href: '#', external: true },
    ],
  },
];

const THEME_KEY = 'semantic-lakehouse:theme';

function resolveInitialMode(): Mode {
  if (typeof window === 'undefined') return Mode.Light;
  const saved = window.localStorage.getItem(THEME_KEY);
  if (saved === 'dark') return Mode.Dark;
  if (saved === 'light') return Mode.Light;
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches
    ? Mode.Dark
    : Mode.Light;
}

export function Layout() {
  const { logout, user } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [navOpen, setNavOpen] = useState(true);
  const [mode, setMode] = useState<Mode>(resolveInitialMode);

  // Apply the mode to Cloudscape on mount + whenever it changes. Emit a
  // DOM event so graph components (D3) can re-render with theme-aware colors.
  useEffect(() => {
    applyMode(mode);
    window.localStorage.setItem(THEME_KEY, mode === Mode.Dark ? 'dark' : 'light');
    window.dispatchEvent(new CustomEvent('themechange', { detail: { mode } }));
  }, [mode]);

  const toggleMode = useCallback(() => {
    setMode((m) => (m === Mode.Dark ? Mode.Light : Mode.Dark));
  }, []);

  // Prefer email, then username, then a neutral fallback. The persona
  // (admin/bi) is surfaced as a secondary label so users can see which
  // Cognito group is driving their Lake Formation policies at a glance.
  const displayName = user?.email ?? user?.username ?? 'Signed in';
  const persona = user?.groups?.find((g) => g === 'admin' || g === 'bi') ?? null;

  return (
    <>
      <TopNavigation
        identity={{
          href: '/',
          title: 'Semantic Lakehouse Demo',
          logo: { src: '', alt: '' },
        }}
        utilities={[
          {
            type: 'button',
            iconName: mode === Mode.Dark ? 'star' : 'star-filled',
            ariaLabel: mode === Mode.Dark ? 'Switch to light mode' : 'Switch to dark mode',
            text: mode === Mode.Dark ? 'Light' : 'Dark',
            onClick: toggleMode,
          },
          {
            type: 'menu-dropdown',
            text: displayName,
            description: persona ? `Persona: ${persona}` : undefined,
            iconName: 'user-profile',
            items: [
              { id: 'signout', text: 'Sign out' },
            ],
            onItemClick: ({ detail }) => {
              if (detail.id === 'signout') logout();
            },
          },
        ]}
      />
      <AppLayout
        navigation={
          <SideNavigation
            header={{ text: 'Navigation', href: '/' }}
            activeHref={location.pathname}
            items={NAV_ITEMS}
            onFollow={(e) => {
              e.preventDefault();
              if (e.detail.href && !e.detail.external) {
                navigate(e.detail.href);
              }
            }}
          />
        }
        navigationOpen={navOpen}
        onNavigationChange={({ detail }) => setNavOpen(detail.open)}
        toolsHide
        content={<Outlet />}
      />
    </>
  );
}
