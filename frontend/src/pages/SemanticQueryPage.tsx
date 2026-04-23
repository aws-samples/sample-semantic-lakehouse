import { useState } from 'react';
import ContentLayout from '@cloudscape-design/components/content-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Button from '@cloudscape-design/components/button';
import Alert from '@cloudscape-design/components/alert';
import Table from '@cloudscape-design/components/table';
import Box from '@cloudscape-design/components/box';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Flashbar from '@cloudscape-design/components/flashbar';
import { useOntology } from '../context/OntologyContext';
import apiClient from '../api/client';

interface SemanticResult {
  nodes: Array<{ id: string; label?: string; properties?: Record<string, unknown>; [k: string]: unknown }>;
  edges: Array<{ source: string; target: string; label: string; [k: string]: unknown }>;
  matchedNodeIds?: string[];
  _mock?: boolean;
  _mockReason?: string;
  error?: string;
}

export function SemanticQueryPage() {
  const { highlightNodes, highlightEdges } = useOntology();
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [agentError, setAgentError] = useState<string | null>(null);
  const [result, setResult] = useState<SemanticResult | null>(null);
  const [mockWarning, setMockWarning] = useState<string | null>(null);

  const handleSubmit = async () => {
    if (!query.trim()) return;
    setLoading(true);
    setError(null);
    setAgentError(null);
    setResult(null);
    try {
      const res = await apiClient.post<SemanticResult>('/query/semantic', { query });
      setResult({
        nodes: res.data?.nodes ?? [],
        edges: res.data?.edges ?? [],
        matchedNodeIds: res.data?.matchedNodeIds ?? [],
      });
      if (res.data?._mock) {
        setMockWarning(res.data._mockReason || 'Results are simulated. Configure AgentCore Gateway for real queries.');
      }
      if (res.data?.error) {
        setAgentError(res.data.error);
      }
      const nodeIds = res.data?.matchedNodeIds ?? res.data?.nodes?.map((n) => n.id) ?? [];
      if (nodeIds.length) highlightNodes(nodeIds);
      const edgeKeys = res.data.edges?.map((e) => `${e.source}->${e.target}`) ?? [];
      if (edgeKeys.length) highlightEdges(edgeKeys);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Query failed');
    } finally {
      setLoading(false);
    }
  };

  return (
    <ContentLayout
      header={
        <Header variant="h1" description="Query the ontology graph to explore entity relationships">
          Semantic Query
        </Header>
      }
    >
      <SpaceBetween size="l">
        <Container>
          <FormField label="Semantic graph query" description="e.g. 'find all entities related to customers'" stretch>
            <div style={{ display: 'flex', gap: '8px', width: '100%', alignItems: 'flex-start' }}>
              <div style={{ flex: 1, minWidth: 0 }}>
                <Input
                  value={query}
                  onChange={({ detail }) => setQuery(detail.value)}
                  onKeyDown={({ detail }) => { if (detail.key === 'Enter') handleSubmit(); }}
                  placeholder="Enter a graph query..."
                  disabled={loading}
                />
              </div>
              <Button variant="primary" onClick={handleSubmit} loading={loading} disabled={!query.trim()}>
                Submit
              </Button>
            </div>
          </FormField>
        </Container>

        {error && <Alert type="error" dismissible onDismiss={() => setError(null)}>{error}</Alert>}

        {agentError && (
          <Alert type="warning" dismissible onDismiss={() => setAgentError(null)} header="Agent could not complete the query">
            {agentError}
          </Alert>
        )}

        {mockWarning && (
          <Flashbar items={[{
            type: 'warning',
            dismissible: true,
            dismissLabel: 'Dismiss',
            onDismiss: () => setMockWarning(null),
            content: mockWarning,
            id: 'mock-warning',
          }]} />
        )}

        {result && (
          <ColumnLayout columns={2}>
            <Table
              header={<Header variant="h2" counter={`(${result.nodes?.length ?? 0})`}>Matched Nodes</Header>}
              columnDefinitions={[
                { id: 'id', header: 'ID', cell: (item) => item.id, sortingField: 'id' },
                { id: 'label', header: 'Label', cell: (item) => item.label ?? '' },
                {
                  id: 'properties',
                  header: 'Properties',
                  cell: (item) => {
                    const props = item.properties ?? {};
                    return Object.entries(props).map(([k, v]) => `${k}: ${v}`).join(', ');
                  },
                },
              ]}
              items={result.nodes ?? []}
              variant="embedded"
              empty={
                <Box textAlign="center" color="inherit" padding="l">
                  <b>No nodes matched</b>
                </Box>
              }
            />

            <Table
              header={<Header variant="h2" counter={`(${result.edges?.length ?? 0})`}>Matched Edges</Header>}
              columnDefinitions={[
                { id: 'source', header: 'Source', cell: (item) => item.source },
                { id: 'label', header: 'Relationship', cell: (item) => item.label },
                { id: 'target', header: 'Target', cell: (item) => item.target },
              ]}
              items={result.edges ?? []}
              variant="embedded"
              empty={
                <Box textAlign="center" color="inherit" padding="l">
                  <b>No edges matched</b>
                </Box>
              }
            />
          </ColumnLayout>
        )}
      </SpaceBetween>
    </ContentLayout>
  );
}
