import { useRef, useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Alert from '@cloudscape-design/components/alert';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import ContentLayout from '@cloudscape-design/components/content-layout';
import OntologyGraph, { type OntologyGraphHandle } from '../components/OntologyGraph';
import { useOntology } from '../context/OntologyContext';
import apiClient from '../api/client';

export function OntologyPage() {
  const graphRef = useRef<OntologyGraphHandle | null>(null);
  const { loading, error, fetchOntology } = useOntology();
  const [syncing, setSyncing] = useState(false);
  const [syncError, setSyncError] = useState<string | null>(null);
  const [syncResult, setSyncResult] = useState<string | null>(null);

  const handleSync = async () => {
    setSyncing(true);
    setSyncError(null);
    setSyncResult(null);
    try {
      const res = await apiClient.post('/ontology/sync');
      const d = res.data;
      setSyncResult(
        `Synced at ${d.syncTimestamp ?? 'now'} — ${d.entityCounts?.vertices ?? '?'} vertices, ${d.entityCounts?.edges ?? '?'} edges`
      );
      await fetchOntology();
    } catch (err: unknown) {
      setSyncError(err instanceof Error ? err.message : 'Sync failed');
    } finally {
      setSyncing(false);
    }
  };

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => fetchOntology()} iconName="refresh">Refresh</Button>
              <Button variant="primary" onClick={handleSync} loading={syncing}>
                Sync Ontology
              </Button>
            </SpaceBetween>
          }
          description="Interactive force-directed graph of the Customer 360 semantic ontology"
        >
          Ontology Graph
        </Header>
      }
    >
      <SpaceBetween size="l">
        {syncResult && (
          <Alert type="success" dismissible onDismiss={() => setSyncResult(null)}>
            {syncResult}
          </Alert>
        )}
        {syncError && (
          <Alert type="error" dismissible onDismiss={() => setSyncError(null)}>
            {syncError}
          </Alert>
        )}
        {error && <Alert type="error">{error}</Alert>}

        <Container
          header={
            <Header variant="h2" info={loading ? <StatusIndicator type="loading">Loading</StatusIndicator> : undefined}>
              Graph
            </Header>
          }
        >
          <div style={{ minHeight: 500 }}>
            <OntologyGraph ref={graphRef} />
          </div>
        </Container>
      </SpaceBetween>
    </ContentLayout>
  );
}
