import { createContext, useContext, useState, useCallback, useEffect, type ReactNode } from 'react';
import apiClient from '../api/client';

export interface OntologyVertex {
  id: string;
  type: 'table' | 'column' | string;
  properties: Record<string, unknown>;
}

export interface OntologyEdge {
  source: string;
  target: string;
  label: string;
  properties?: Record<string, unknown>;
}

export interface OntologyData {
  vertices: OntologyVertex[];
  edges: OntologyEdge[];
}

interface OntologyContextValue {
  data: OntologyData | null;
  loading: boolean;
  error: string | null;
  highlightedNodeIds: string[];
  highlightedEdgeKeys: string[];
  fetchOntology: () => Promise<void>;
  highlightNodes: (nodeIds: string[], durationMs?: number) => void;
  highlightEdges: (edgeKeys: string[], durationMs?: number) => void;
  clearHighlights: () => void;
}

const OntologyContext = createContext<OntologyContextValue | null>(null);

export function OntologyProvider({ children }: { children: ReactNode }) {
  const [data, setData] = useState<OntologyData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [highlightedNodeIds, setHighlightedNodeIds] = useState<string[]>([]);
  const [highlightedEdgeKeys, setHighlightedEdgeKeys] = useState<string[]>([]);

  const fetchOntology = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.get<OntologyData>('/ontology');
      setData({
        vertices: res.data?.vertices ?? [],
        edges: res.data?.edges ?? [],
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'Failed to fetch ontology';
      setError(msg);
    } finally {
      setLoading(false);
    }
  }, []);

  const highlightNodes = useCallback((nodeIds: string[], durationMs = 5000) => {
    const duration = Math.max(durationMs, 5000);
    setHighlightedNodeIds(nodeIds);
    setTimeout(() => setHighlightedNodeIds([]), duration);
  }, []);

  const highlightEdges = useCallback((edgeKeys: string[], durationMs = 5000) => {
    const duration = Math.max(durationMs, 5000);
    setHighlightedEdgeKeys(edgeKeys);
    setTimeout(() => setHighlightedEdgeKeys([]), duration);
  }, []);

  const clearHighlights = useCallback(() => {
    setHighlightedNodeIds([]);
    setHighlightedEdgeKeys([]);
  }, []);

  useEffect(() => {
    fetchOntology();
  }, [fetchOntology]);

  return (
    <OntologyContext.Provider
      value={{
        data,
        loading,
        error,
        highlightedNodeIds,
        highlightedEdgeKeys,
        fetchOntology,
        highlightNodes,
        highlightEdges,
        clearHighlights,
      }}
    >
      {children}
    </OntologyContext.Provider>
  );
}

export function useOntology() {
  const ctx = useContext(OntologyContext);
  if (!ctx) throw new Error('useOntology must be used within OntologyProvider');
  return ctx;
}
