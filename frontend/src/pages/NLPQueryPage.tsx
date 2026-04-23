import { useMemo, useState } from 'react';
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
import Badge from '@cloudscape-design/components/badge';
import Flashbar from '@cloudscape-design/components/flashbar';
import Pagination from '@cloudscape-design/components/pagination';
import { useCollection } from '@cloudscape-design/collection-hooks';
import { useOntology } from '../context/OntologyContext';
import apiClient from '../api/client';

interface NLPResult {
  results: Array<Record<string, unknown>>;
  referencedEntities: string[];
  referencedRelationships: string[];
  _mock?: boolean;
  _mockReason?: string;
  error?: string;
}

export function NLPQueryPage() {
  const { highlightNodes } = useOntology();
  const [query, setQuery] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [agentError, setAgentError] = useState<string | null>(null);
  const [result, setResult] = useState<NLPResult | null>(null);
  const [mockWarning, setMockWarning] = useState<string | null>(null);
  const pageSize = 10;

  const handleSubmit = async () => {
    if (!query.trim()) return;
    setLoading(true);
    setError(null);
    setAgentError(null);
    setResult(null);
    try {
      const res = await apiClient.post<NLPResult>('/query/nlp', { query });
      setResult({
        results: res.data?.results ?? [],
        referencedEntities: res.data?.referencedEntities ?? [],
        referencedRelationships: res.data?.referencedRelationships ?? [],
      });
      if (res.data?._mock) {
        setMockWarning(res.data._mockReason || 'Results are simulated. Configure AgentCore Gateway for real queries.');
      }
      if (res.data?.error) {
        setAgentError(res.data.error);
      }
      if (res.data?.referencedEntities?.length) highlightNodes(res.data.referencedEntities);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Query failed');
    } finally {
      setLoading(false);
    }
  };

  const columns = useMemo(
    () =>
      result?.results?.length
        ? Object.keys(result.results[0]).map((key) => ({
            id: key,
            header: key,
            cell: (item: Record<string, unknown>) => String(item[key] ?? ''),
            sortingField: key,
            sortingComparator: (a: Record<string, unknown>, b: Record<string, unknown>) => {
              const av = a[key];
              const bv = b[key];
              if (av == null && bv == null) return 0;
              if (av == null) return -1;
              if (bv == null) return 1;
              if (typeof av === 'number' && typeof bv === 'number') return av - bv;
              return String(av).localeCompare(String(bv), undefined, { numeric: true });
            },
          }))
        : [],
    [result],
  );

  const items = useMemo(() => result?.results ?? [], [result]);

  const {
    items: visibleItems,
    collectionProps,
    paginationProps,
  } = useCollection(items, {
    sorting: {},
    pagination: { pageSize },
  });

  return (
    <ContentLayout
      header={
        <Header variant="h1" description="Ask questions in natural language and get tabular results from the lakehouse">
          NLP Query
        </Header>
      }
    >
      <SpaceBetween size="l">
        <Container>
          <SpaceBetween size="m">
            <FormField label="Natural language query" description="e.g. 'top customers by lifetime value' or 'show all transactions this month'" stretch>
              <div style={{ display: 'flex', gap: '8px', width: '100%', alignItems: 'flex-start' }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <Input
                    value={query}
                    onChange={({ detail }) => setQuery(detail.value)}
                    onKeyDown={({ detail }) => { if (detail.key === 'Enter') handleSubmit(); }}
                    placeholder="Ask a question..."
                    disabled={loading}
                  />
                </div>
                <Button variant="primary" onClick={handleSubmit} loading={loading} disabled={!query.trim()}>
                  Submit
                </Button>
              </div>
            </FormField>
          </SpaceBetween>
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
          <>
            {(result.referencedEntities?.length > 0 || result.referencedRelationships?.length > 0) && (
              <Container header={<Header variant="h3">Referenced Ontology</Header>}>
                <SpaceBetween direction="horizontal" size="xs">
                  {(result.referencedEntities ?? []).map((e) => <Badge key={e} color="blue">{e}</Badge>)}
                  {(result.referencedRelationships ?? []).map((r) => <Badge key={r} color="grey">{r}</Badge>)}
                </SpaceBetween>
              </Container>
            )}

            <Table
              {...collectionProps}
              header={<Header variant="h2" counter={`(${result.results?.length ?? 0})`}>Results</Header>}
              columnDefinitions={columns}
              items={visibleItems}
              variant="full-page"
              stickyHeader
              empty={
                <Box textAlign="center" color="inherit" padding="l">
                  <b>No results</b>
                  <Box variant="p" color="inherit">Try a different query.</Box>
                </Box>
              }
              pagination={
                (paginationProps.pagesCount ?? 0) > 1 ? (
                  <Pagination {...paginationProps} />
                ) : undefined
              }
            />
          </>
        )}
      </SpaceBetween>
    </ContentLayout>
  );
}
