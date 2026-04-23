import { useRef, useEffect, useState, useCallback, useImperativeHandle, forwardRef, useMemo } from 'react';
import * as d3 from 'd3';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Badge from '@cloudscape-design/components/badge';
import { useOntology, type OntologyVertex, type OntologyEdge } from '../context/OntologyContext';

interface SimNode extends d3.SimulationNodeDatum {
  id: string;
  type: string;
  properties: Record<string, unknown>;
}
interface SimLink extends d3.SimulationLinkDatum<SimNode> {
  label: string;
  properties?: Record<string, unknown>;
}

export interface OntologyGraphHandle {
  highlightNodes: (nodeIds: string[], durationMs?: number) => void;
  centerOnNode: (nodeId: string) => void;
}

/**
 * Graph theme. Cloudscape applies dark mode via the `.awsui-dark-mode` class
 * on `<body>` and scopes all its design tokens (with hashed suffixes) to that
 * selector — so reading CSS custom properties off `<html>` doesn't work. We
 * detect the mode via the class + an explicit event Layout dispatches, and
 * pick a matching palette we own. The two palettes are tuned for contrast on
 * the Cloudscape container backgrounds (light: #ffffff, dark: #0f1b2a).
 */
interface Palette {
  panelBg: string;
  chipBg: string;
  tableFill: string;
  tableStroke: string;
  colFill: string;
  colStroke: string;
  edge: string;
  edgeLabel: string;
  highlight: string;
  nodeText: string;
  tooltipBg: string;
  border: string;
}

const LIGHT_PALETTE: Palette = {
  panelBg: '#ffffff',
  chipBg: '#f4f4f4',
  tableFill: '#0972d3',
  tableStroke: '#0972d3',
  colFill: '#037f0c',
  colStroke: '#037f0c',
  edge: '#8d99a8',
  edgeLabel: '#414d5c',
  highlight: '#ec7211',
  nodeText: '#16191f',
  tooltipBg: '#ffffff',
  border: '#d1d5db',
};

const DARK_PALETTE: Palette = {
  // Cloudscape's dark container surface is ~#0f1b2a with #192534 header — match
  // that here so the popover/detail panel blends with the container chrome.
  panelBg: '#192534',
  chipBg: '#2a3647',
  // Lighter, more saturated strokes so table/column glyphs read against a dark
  // background.
  tableFill: '#539fe5',
  tableStroke: '#89bdee',
  colFill: '#67a353',
  colStroke: '#8fca7a',
  edge: '#7d8998',
  edgeLabel: '#d1d5db',
  highlight: '#ffa953',
  nodeText: '#f4f4f4',
  tooltipBg: '#192534',
  border: '#414d5c',
};

function isDarkMode(): boolean {
  if (typeof document === 'undefined') return false;
  // Cloudscape sets this class on <body> when applyMode(Mode.Dark) runs.
  return document.body.classList.contains('awsui-dark-mode');
}

function resolvePalette(): Palette {
  return isDarkMode() ? DARK_PALETTE : LIGHT_PALETTE;
}

const OntologyGraph = forwardRef<OntologyGraphHandle>(function OntologyGraph(_props, ref) {
  const { data, highlightedNodeIds, highlightedEdgeKeys } = useOntology();
  const svgRef = useRef<SVGSVGElement>(null);
  const simRef = useRef<d3.Simulation<SimNode, SimLink> | null>(null);
  const zoomRef = useRef<d3.ZoomBehavior<SVGSVGElement, unknown> | null>(null);
  const nodesRef = useRef<SimNode[]>([]);
  const linksRef = useRef<SimLink[]>([]);

  const [palette, setPalette] = useState<Palette>(resolvePalette);
  const [tooltip, setTooltip] = useState<{ visible: boolean; x: number; y: number; node: SimNode | null }>({ visible: false, x: 0, y: 0, node: null });
  const [detail, setDetail] = useState<{ visible: boolean; node: SimNode | null; edges: SimLink[] }>({ visible: false, node: null, edges: [] });
  const [localHL, setLocalHL] = useState<string[]>([]);
  const allHL = useMemo(() => [...new Set([...highlightedNodeIds, ...localHL])], [highlightedNodeIds, localHL]);

  // Re-read the palette when the app toggles theme. Layout dispatches
  // `themechange` when `applyMode` runs, which is when `.awsui-dark-mode`
  // lands on <body>. Also watch OS-level changes — Layout initializes from
  // that preference if no saved choice exists.
  useEffect(() => {
    const onThemeChange = () => setPalette(resolvePalette());
    window.addEventListener('themechange', onThemeChange);
    const mq = window.matchMedia?.('(prefers-color-scheme: dark)');
    mq?.addEventListener?.('change', onThemeChange);
    return () => {
      window.removeEventListener('themechange', onThemeChange);
      mq?.removeEventListener?.('change', onThemeChange);
    };
  }, []);

  const highlightNodesLocal = useCallback((ids: string[], ms = 5000) => {
    setLocalHL(ids);
    setTimeout(() => setLocalHL([]), Math.max(ms, 5000));
  }, []);

  const centerOnNode = useCallback((id: string) => {
    const svg = svgRef.current;
    if (!svg || !zoomRef.current) return;
    const n = nodesRef.current.find((nd) => nd.id === id);
    if (!n || n.x == null || n.y == null) return;
    const t = d3.zoomIdentity.translate(svg.clientWidth / 2 - n.x, svg.clientHeight / 2 - n.y);
    d3.select(svg).transition().duration(600).call(zoomRef.current.transform, t);
  }, []);

  useImperativeHandle(ref, () => ({ highlightNodes: highlightNodesLocal, centerOnNode }), [highlightNodesLocal, centerOnNode]);

  const zoomBy = useCallback((factor: number) => {
    const svg = svgRef.current;
    if (!svg || !zoomRef.current) return;
    d3.select(svg).transition().duration(250).call(zoomRef.current.scaleBy, factor);
  }, []);

  const resetZoom = useCallback(() => {
    const svg = svgRef.current;
    if (!svg || !zoomRef.current) return;
    d3.select(svg).transition().duration(350).call(zoomRef.current.transform, d3.zoomIdentity);
  }, []);

  // Build/rebuild the graph when data or palette changes.
  useEffect(() => {
    if (!data || !svgRef.current) return;
    const svg = d3.select(svgRef.current);
    const W = svgRef.current.clientWidth || 900;
    const H = svgRef.current.clientHeight || 600;
    svg.selectAll('*').remove();

    const nodes: SimNode[] = (data.vertices ?? []).map((v: OntologyVertex) => ({ id: v.id, type: v.type, properties: v.properties }));
    const nodeMap = new Map(nodes.map((n) => [n.id, n]));
    const links: SimLink[] = (data.edges ?? [])
      .filter((e: OntologyEdge) => nodeMap.has(e.source) && nodeMap.has(e.target))
      .map((e: OntologyEdge) => ({ source: e.source, target: e.target, label: e.label, properties: e.properties }));
    nodesRef.current = nodes;
    linksRef.current = links;

    const defs = svg.append('defs');

    // Arrow markers — one default, one highlighted.
    defs.append('marker').attr('id', 'arrow').attr('viewBox', '0 -5 10 10').attr('refX', 28).attr('refY', 0)
      .attr('markerWidth', 8).attr('markerHeight', 8).attr('orient', 'auto')
      .append('path').attr('d', 'M0,-4L8,0L0,4').attr('fill', palette.edge).attr('opacity', 0.8);

    defs.append('marker').attr('id', 'arrow-hl').attr('viewBox', '0 -5 10 10').attr('refX', 28).attr('refY', 0)
      .attr('markerWidth', 8).attr('markerHeight', 8).attr('orient', 'auto')
      .append('path').attr('d', 'M0,-4L8,0L0,4').attr('fill', palette.highlight);

    const g = svg.append('g');
    const zoom = d3.zoom<SVGSVGElement, unknown>().scaleExtent([0.1, 5]).on('zoom', (e) => g.attr('transform', e.transform));
    svg.call(zoom);
    zoomRef.current = zoom;

    const link = g.append('g').attr('class', 'links').selectAll<SVGPathElement, SimLink>('path')
      .data(links).join('path')
      .attr('fill', 'none')
      .attr('stroke', palette.edge)
      .attr('stroke-width', 1.5)
      .attr('stroke-opacity', 0.6)
      .attr('stroke-dasharray', '6,3')
      .attr('marker-end', 'url(#arrow)');

    const edgeLabel = g.append('g').attr('class', 'edge-labels').selectAll<SVGTextElement, SimLink>('text')
      .data(links).join('text')
      .attr('font-size', 10)
      .attr('fill', palette.edgeLabel)
      .attr('text-anchor', 'middle')
      .attr('font-family', "'Amazon Ember', -apple-system, sans-serif")
      .text((d) => d.label.replace(/_/g, ' '));

    const node = g.append('g').attr('class', 'nodes').selectAll<SVGGElement, SimNode>('g')
      .data(nodes).join('g')
      .style('cursor', 'pointer')
      .call(d3.drag<SVGGElement, SimNode>()
        .on('start', (e, d) => { if (!e.active) sim.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
        .on('drag', (e, d) => { d.fx = e.x; d.fy = e.y; })
        .on('end', (e, d) => { if (!e.active) sim.alphaTarget(0); d.fx = null; d.fy = null; })
      );

    // Table nodes: rounded rectangles
    node.filter((d) => d.type === 'table').each(function () {
      const el = d3.select(this);
      el.append('rect')
        .attr('x', -44).attr('y', -18).attr('width', 88).attr('height', 36)
        .attr('rx', 8).attr('ry', 8)
        .attr('fill', palette.tableFill)
        .attr('fill-opacity', 0.18)
        .attr('stroke', palette.tableStroke).attr('stroke-width', 1.5);
    });

    // Column nodes: circles
    node.filter((d) => d.type !== 'table').each(function () {
      d3.select(this).append('circle')
        .attr('r', 12)
        .attr('fill', palette.colFill)
        .attr('fill-opacity', 0.2)
        .attr('stroke', palette.colStroke).attr('stroke-width', 1.5);
    });

    // Labels
    node.append('text')
      .attr('dy', 0)
      .attr('text-anchor', 'middle')
      .attr('dominant-baseline', 'central')
      .attr('font-size', (d) => d.type === 'table' ? 11 : 9)
      .attr('font-weight', (d) => d.type === 'table' ? '600' : '400')
      .attr('fill', palette.nodeText)
      .attr('font-family', "'Amazon Ember', -apple-system, sans-serif")
      .attr('pointer-events', 'none')
      .text((d) => {
        const name = (d.properties.tableName as string) || (d.properties.columnName as string) || d.id;
        return d.type === 'table' ? name.replace(/_/g, ' ') : name;
      });

    // Hover
    node.on('mouseenter', (event, d) => {
      d3.select(event.currentTarget).select('rect,circle')
        .transition().duration(200)
        .attr('stroke-width', 3);
      setTooltip({ visible: true, x: event.pageX + 14, y: event.pageY - 14, node: d });
    }).on('mouseleave', (event) => {
      d3.select(event.currentTarget).select('rect,circle')
        .transition().duration(200)
        .attr('stroke-width', 1.5);
      setTooltip({ visible: false, x: 0, y: 0, node: null });
    });

    // Click → open detail panel
    node.on('click', (_e, d) => {
      const conn = links.filter((l) => {
        const s = typeof l.source === 'object' ? (l.source as SimNode).id : l.source;
        const t = typeof l.target === 'object' ? (l.target as SimNode).id : l.target;
        return s === d.id || t === d.id;
      });
      setDetail({ visible: true, node: d, edges: conn });
    });

    const sim = d3.forceSimulation<SimNode>(nodes)
      .force('link', d3.forceLink<SimNode, SimLink>(links).id((d) => d.id).distance(160))
      .force('charge', d3.forceManyBody().strength(-400))
      .force('center', d3.forceCenter(W / 2, H / 2))
      .force('collision', d3.forceCollide().radius(50));

    sim.on('tick', () => {
      link.attr('d', (d) => {
        const s = d.source as SimNode;
        const t = d.target as SimNode;
        const dx = t.x! - s.x!;
        const dy = t.y! - s.y!;
        const dr = Math.sqrt(dx * dx + dy * dy) * 1.2;
        return `M${s.x},${s.y}A${dr},${dr} 0 0,1 ${t.x},${t.y}`;
      });
      edgeLabel
        .attr('x', (d) => ((d.source as SimNode).x! + (d.target as SimNode).x!) / 2)
        .attr('y', (d) => ((d.source as SimNode).y! + (d.target as SimNode).y!) / 2 - 6);
      node.attr('transform', (d) => `translate(${d.x},${d.y})`);
    });

    simRef.current = sim;
    return () => { sim.stop(); };
  }, [data, palette]);

  // Highlighting — retint nodes/edges without rebuilding the simulation.
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const sel = d3.select(svg);

    sel.selectAll<SVGGElement, SimNode>('.nodes g').select<SVGGraphicsElement>('rect,circle')
      .transition().duration(300)
      .attr('stroke', (d: SimNode) => d.type === 'table' ? palette.tableStroke : palette.colStroke)
      .attr('stroke-width', 1.5)
      .attr('fill', (d: SimNode) => d.type === 'table' ? palette.tableFill : palette.colFill)
      .attr('fill-opacity', (d: SimNode) => d.type === 'table' ? 0.18 : 0.2);

    sel.selectAll<SVGPathElement, SimLink>('.links path')
      .transition().duration(300)
      .attr('stroke', palette.edge).attr('stroke-width', 1.5).attr('stroke-opacity', 0.6)
      .attr('marker-end', 'url(#arrow)');

    if (allHL.length > 0) {
      const s = new Set(allHL);
      sel.selectAll<SVGGElement, SimNode>('.nodes g').filter((d) => s.has(d.id))
        .select<SVGGraphicsElement>('rect,circle')
        .transition().duration(400)
        .attr('fill', palette.highlight).attr('fill-opacity', 0.25)
        .attr('stroke', palette.highlight).attr('stroke-width', 3);
    }

    if (highlightedEdgeKeys.length > 0) {
      const ek = new Set(highlightedEdgeKeys);
      sel.selectAll<SVGPathElement, SimLink>('.links path')
        .filter((d) => {
          if (!d || !d.label) return false;
          const sId = typeof d.source === 'object' ? (d.source as SimNode).id : String(d.source);
          const tId = typeof d.target === 'object' ? (d.target as SimNode).id : String(d.target);
          return ek.has(`${sId}->${tId}`) || ek.has(d.label);
        })
        .transition().duration(400)
        .attr('stroke', palette.highlight).attr('stroke-width', 3).attr('stroke-opacity', 1)
        .attr('marker-end', 'url(#arrow-hl)');
    }
  }, [allHL, highlightedEdgeKeys, palette]);

  const nodeLabel = (n: SimNode) => (n.properties.tableName as string) || (n.properties.columnName as string) || n.id;
  const edgeSourceId = (l: SimLink) => typeof l.source === 'object' ? (l.source as SimNode).id : String(l.source);
  const edgeTargetId = (l: SimLink) => typeof l.target === 'object' ? (l.target as SimNode).id : String(l.target);

  return (
    <div style={{ position: 'relative', width: '100%', height: '100%', minHeight: 550 }}>
      <svg
        ref={svgRef}
        style={{
          width: '100%',
          height: '100%',
          minHeight: 550,
          // No explicit background — the graph blends with the Cloudscape
          // Container it sits inside and follows the theme automatically.
          background: 'transparent',
          borderRadius: 8,
        }}
      />

      {/* Zoom controls */}
      <div
        style={{
          position: 'absolute',
          right: 12,
          top: 12,
          display: 'flex',
          flexDirection: 'column',
          gap: 4,
          padding: 4,
          borderRadius: 8,
          background: palette.panelBg,
          border: `1px solid ${palette.border}`,
          boxShadow: '0 2px 8px rgba(0,0,0,0.08)',
        }}
      >
        <Button
          variant="icon"
          iconName="zoom-in"
          ariaLabel="Zoom in"
          onClick={() => zoomBy(1.4)}
        />
        <Button
          variant="icon"
          iconName="zoom-out"
          ariaLabel="Zoom out"
          onClick={() => zoomBy(1 / 1.4)}
        />
        <Button
          variant="icon"
          iconName="refresh"
          ariaLabel="Reset zoom"
          onClick={resetZoom}
        />
      </div>

      {/* Tooltip (follows cursor) */}
      {tooltip.visible && tooltip.node && (
        <div
          style={{
            position: 'fixed',
            left: tooltip.x,
            top: tooltip.y,
            zIndex: 1000,
            pointerEvents: 'none',
            background: palette.tooltipBg,
            border: `1px solid ${palette.border}`,
            borderRadius: 8,
            padding: '10px 14px',
            maxWidth: 280,
            boxShadow: '0 8px 24px rgba(0,0,0,0.18)',
            color: palette.nodeText,
            fontFamily: "'Amazon Ember', -apple-system, sans-serif",
          }}
        >
          <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 4 }}>
            {nodeLabel(tooltip.node)}
          </div>
          <div style={{ fontSize: 11, marginBottom: 6 }}>
            <Badge color={tooltip.node.type === 'table' ? 'blue' : 'green'}>{tooltip.node.type}</Badge>
          </div>
          {Object.entries(tooltip.node.properties).slice(0, 5).map(([k, v]) => (
            <div key={k} style={{ fontSize: 11, opacity: 0.8, marginTop: 2 }}>
              <span style={{ opacity: 0.7 }}>{k}:</span> {String(v)}
            </div>
          ))}
        </div>
      )}

      {/* Detail panel */}
      {detail.visible && detail.node && (
        <div
          style={{
            position: 'absolute',
            right: 0,
            top: 0,
            width: 300,
            height: '100%',
            background: palette.panelBg,
            borderLeft: `1px solid ${palette.border}`,
            borderRadius: '0 8px 8px 0',
            padding: 20,
            overflowY: 'auto',
            boxShadow: '-4px 0 16px rgba(0,0,0,0.12)',
            color: palette.nodeText,
            fontFamily: "'Amazon Ember', -apple-system, sans-serif",
          }}
        >
          <SpaceBetween size="m">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <Box variant="h3">{nodeLabel(detail.node)}</Box>
              <Button
                variant="icon"
                iconName="close"
                ariaLabel="Close"
                onClick={() => setDetail({ visible: false, node: null, edges: [] })}
              />
            </div>
            <Badge color={detail.node.type === 'table' ? 'blue' : 'green'}>{detail.node.type}</Badge>
            <div>
              {Object.entries(detail.node.properties).map(([k, v]) => (
                <div key={k} style={{ fontSize: 12, marginBottom: 4 }}>
                  <span style={{ fontWeight: 600, opacity: 0.7 }}>{k}:</span> {String(v)}
                </div>
              ))}
            </div>
            {detail.edges.length > 0 && (
              <div>
                <Box variant="h4">Relationships ({detail.edges.length})</Box>
                {detail.edges.map((e, i) => (
                  <div
                    key={i}
                    style={{
                      fontSize: 11,
                      marginTop: 4,
                      padding: '4px 8px',
                      background: palette.chipBg,
                      border: `1px solid ${palette.border}`,
                      borderRadius: 4,
                    }}
                  >
                    {edgeSourceId(e)} →{' '}
                    <span style={{ color: palette.highlight }}>{e.label.replace(/_/g, ' ')}</span>{' '}
                    → {edgeTargetId(e)}
                  </div>
                ))}
              </div>
            )}
          </SpaceBetween>
        </div>
      )}
    </div>
  );
});

export default OntologyGraph;
