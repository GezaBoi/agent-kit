import { useRpc, type PluginScreenProps } from '@getpaseo/plugin/client';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { Pressable, ScrollView, Text, View, type TextStyle } from 'react-native';
import { projectsRpc, type AgentView, type Fleet } from '../shared/projects';

const date = (value: string | null | undefined) => value ? new Date(value).toLocaleString() : 'none yet';
const PREVIEW = 5;
const fleetNames = { permission: 'Permission wait', error: 'Agent error', orphan: 'Parent unavailable', context: 'Large context', 'schedule-dead': 'Schedule target unavailable', 'schedule-repeat': 'Repeating schedule' };

export function ProjectsScreen({ theme, layout, navigation, host }: PluginScreenProps) {
    const colors = theme.colors;
    const rpc = useRpc(projectsRpc), client = useQueryClient();
    const key = ['dev-insights-projects', host.id];
    const [expanded, setExpanded] = useState<Record<string, boolean>>({});
    const query = useQuery({ queryKey: key, queryFn: () => rpc({ refresh: false }), staleTime: 1000,
        refetchInterval: q => q.state.data?.refreshing ? 2000 : 15000, retry: false, refetchOnWindowFocus: true });
    const refresh = useMutation({ mutationFn: () => rpc({ refresh: true }), onSuccess: data => client.setQueryData(key, data) });
    const data = query.data;
    const text: TextStyle = { color: colors.foreground, fontSize: 14 };
    const muted: TextStyle = { color: colors.foregroundMuted, fontSize: 12 };
    const heading: TextStyle = { ...text, fontSize: 18, fontWeight: '600' };
    const tint = (status: string) => ['error', 'failed'].includes(status) ? colors.statusDanger
        : ['permission', 'attention', 'pending', 'stale', 'unavailable'].includes(status) ? colors.statusWarning
        : ['running', 'passed', 'ready'].includes(status) ? colors.statusSuccess : colors.foregroundMuted;
    const button = (label: string, onPress: () => void, disabled = false) => <Pressable accessibilityRole="button" accessibilityLabel={label}
        accessibilityState={{ disabled }} disabled={disabled} onPress={onPress}
        style={{ paddingHorizontal: 12, minHeight: 44, justifyContent: 'center', backgroundColor: colors.surface2, borderRadius: 8, opacity: disabled ? 0.5 : 1 }}>
        <Text style={text}>{label}</Text>
    </Pressable>;
    const agent = (a: AgentView) => <View key={a.id} style={{ gap: 2, paddingVertical: 4 }}>
        {navigation?.openAgent ? <Pressable accessibilityRole="button" accessibilityLabel={'Open ' + a.title}
            onPress={() => navigation.openAgent({ agentId: a.id, serverId: host.id })} style={{ minHeight: 44, justifyContent: 'center' }}>
            <Text style={{ ...text, color: colors.accent }}>{a.title}</Text>
        </Pressable> : <Text selectable style={text}>{a.title} · {a.id.slice(0, 8)}</Text>}
        <Text style={{ ...muted, color: tint((a.permissions ?? 0) > 0 ? 'permission' : a.attention ? 'attention' : a.status) }}>
            {a.status}{a.attention ? ' · needs owner attention' : ''}{a.permissions === null ? ' · permissions unavailable' : a.permissions > 0 ? ` · ${a.permissions} pending permission${a.permissions === 1 ? '' : 's'}` : ''}
        </Text>
        <Text style={muted}>Updated {date(a.updatedAt)}</Text>
    </View>;
    const toggle = (id: string) => setExpanded(previous => ({ ...previous, [id]: !previous[id] }));
    const more = (id: string, hidden: number) => hidden > 0 || expanded[id] ? <Pressable accessibilityRole="button" accessibilityState={{ expanded: !!expanded[id] }}
        onPress={() => toggle(id)} style={{ minHeight: 44, justifyContent: 'center' }}>
        <Text style={{ ...muted, color: colors.accent }}>{expanded[id] ? 'Show fewer' : `Show ${hidden} more`}</Text>
    </Pressable> : null;
    const linkedFleet = new Set(data?.projects.flatMap(p => p.fleet) ?? []);
    // RPC decoding creates separate objects, so compare safe fields rather than references.
    const fleetKey = (f: Fleet['findings'][number]) => [f.category, f.agentId, f.targetId, f.lastSentAt].join('/');
    const attached = new Set([...linkedFleet].map(fleetKey));
    const unattached = data?.fleet.findings.filter(f => !attached.has(fleetKey(f))) ?? [];
    const error = data?.error ?? (query.error || refresh.error ? 'Project status is unavailable. Last available data is shown when present.' : null);
    return <ScrollView style={{ flex: 1, backgroundColor: colors.surface0 }} contentContainerStyle={{ padding: layout.compact ? 12 : 24, gap: 16, paddingBottom: 40 }}>
        <View style={{ flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <View style={{ gap: 4 }}>
                <Text style={{ ...heading, fontSize: layout.compact ? 22 : 28 }}>Projects</Text>
                <Text style={muted}>{data?.projects.length ?? 0} projects · {data?.projects.reduce((n, p) => n + p.liveAgents, 0) ?? 0} live agents</Text>
            </View>
            {button(refresh.isPending || data?.refreshing ? 'Refreshing…' : 'Refresh', () => refresh.mutate(), refresh.isPending || !!data?.refreshing)}
        </View>
        <Text style={muted}>Agent status updated {date(data?.fetchedAt)}{data?.refreshing ? ' · refreshing in background' : ''}</Text>
        {error && <Text accessibilityRole="alert" style={{ ...text, color: colors.statusWarning }}>{error}</Text>}
        {data?.warnings.map(w => <Text key={w} style={{ ...muted, color: colors.statusWarning }}>{w}</Text>)}
        {!data?.fetchedAt && !error && <Text style={text}>Loading project status…</Text>}
        {data?.fetchedAt && data.projects.length === 0 && <Text style={text}>No projects or live agents found.</Text>}
        {data?.projects.map(p => <View key={p.id} style={{ backgroundColor: colors.surface1, borderRadius: 12, padding: layout.compact ? 12 : 20, gap: 12 }}>
            <View style={{ flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-between', gap: 8 }}>
                <Text style={heading}>{p.name}</Text>
                <Text style={muted}>{p.liveAgents} live · {p.work.length} work groups</Text>
            </View>
            {p.mainOrchestrators.length > 0 && <View style={{ gap: 4 }}><Text style={{ ...text, fontWeight: '600' }}>Main Orchestrator</Text>{p.mainOrchestrators.map(agent)}</View>}
            {p.orchestrators.length > 0 ? <View style={{ gap: 4 }}><Text style={{ ...text, fontWeight: '600' }}>Orchestrator</Text>{p.orchestrators.map(agent)}</View>
                : p.mainOrchestrators.length === 0 && <Text style={muted}>No live orchestrator</Text>}
            {p.problems.length > 0 && <View style={{ gap: 4 }}>
                <Text style={{ ...text, color: colors.statusWarning, fontWeight: '600' }}>Needs attention</Text>
                {p.problems.map(problem => <Pressable key={problem.category + problem.agent.id} accessibilityRole={navigation?.openAgent ? 'button' : 'text'}
                    onPress={() => navigation?.openAgent?.({ agentId: problem.agent.id, serverId: host.id })} style={{ minHeight: 44, justifyContent: 'center' }}>
                    <Text style={{ ...text, color: tint(problem.category) }}>{problem.category === 'permission' ? `${problem.agent.permissions} pending permissions` : 'Recent agent error'} · {problem.agent.title} · {problem.agent.id.slice(0, 8)}</Text>
                </Pressable>)}
            </View>}
            <View style={{ gap: 8 }}>
                <Text style={{ ...text, fontWeight: '600' }}>Work</Text>
                {p.work.length === 0 && <Text style={muted}>No live workers.</Text>}
                {p.work.map(w => <View key={w.id} style={{ borderTopWidth: 1, borderColor: colors.border, paddingTop: 8, gap: 4 }}>
                    <Pressable accessibilityRole="button" accessibilityLabel={w.name} accessibilityState={{ expanded: !!expanded[w.id] }}
                        onPress={() => toggle(w.id)} style={{ minHeight: 44, justifyContent: 'center', gap: 4 }}>
                        <Text style={text}>{w.name}</Text>
                        <Text style={{ ...muted, color: tint(w.status) }}>{w.status} · {w.statusCounts.map(s => `${s.count} ${s.status}`).join(' · ')}</Text>
                        <Text style={muted}>{w.roles.map(r => `${r.count} ${r.role}`).join(' · ')} · {expanded[w.id] ? 'hide' : 'show'} agents</Text>
                    </Pressable>
                    {expanded[w.id] && w.agents.map(agent)}
                </View>)}
            </View>
            <View style={{ borderTopWidth: 1, borderColor: colors.border, paddingTop: 12, gap: 8 }}>
                <Text style={{ ...text, fontWeight: '600' }}>Open pull requests</Text>
                <Text style={muted}>Last good data: {date(p.prs.fetchedAt)}</Text>
                {p.prs.error && <Text style={{ ...muted, color: colors.statusWarning }}>{p.prs.error}</Text>}
                {p.prs.state === 'loading' && <Text style={muted}>Loading pull requests…</Text>}
                {p.prs.state === 'ready' && p.prs.items.length === 0 && <Text style={muted}>No open pull requests.</Text>}
                {(expanded['prs:' + p.id] ? p.prs.items : p.prs.items.slice(0, PREVIEW)).map(pr => <View key={pr.number} style={{ gap: 4 }}>
                    <Text style={text}>#{pr.number} {pr.title}{pr.draft ? ' · draft' : ''}</Text>
                    <Text style={{ ...muted, color: tint(pr.ci) }}>CI {pr.ci} · {pr.review} · {pr.branch}</Text>
                    {pr.url && <Text selectable style={{ ...muted, color: colors.accent }}>{pr.url}</Text>}
                </View>)}
                {more('prs:' + p.id, p.prs.items.length - PREVIEW)}
            </View>
            {p.fleet.length > 0 && <View style={{ gap: 4 }}><Text style={{ ...text, fontWeight: '600' }}>Fleet watch reports</Text>
                {p.fleet.map((f, i) => <Text key={i} style={muted}>{fleetNames[f.category]} · {(f.agentId ?? f.targetId)?.slice(0, 8) ?? 'unknown agent'} · last sent {date(f.lastSentAt)}</Text>)}
            </View>}
            {p.workspaces.length > 0 && <View style={{ gap: 4 }}>
                <Pressable accessibilityRole="button" accessibilityState={{ expanded: !!expanded['ws:' + p.id] }} onPress={() => toggle('ws:' + p.id)}
                    style={{ minHeight: 44, justifyContent: 'center' }}>
                    <Text style={{ ...muted, color: colors.accent }}>{p.workspaces.length} workspace{p.workspaces.length === 1 ? '' : 's'} · {expanded['ws:' + p.id] ? 'hide' : 'show'}</Text>
                </Pressable>
                {expanded['ws:' + p.id] && <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>{p.workspaces.map(w => <View key={w.id}>{navigation?.openWorkspace ? button('Open ' + w.name, () => navigation.openWorkspace({ workspaceId: w.id, serverId: host.id }))
                    : <Text selectable style={muted}>{w.name} · {w.id.slice(0, 8)}</Text>}</View>)}</View>}
            </View>}
        </View>)}
        <View style={{ gap: 6 }}>
            <Text style={heading}>Fleet watch</Text>
            <Text style={muted}>{data?.fleet.available ? `Last check ${date(data.fleet.observedAt)}${data.fleet.stale ? ' · stale' : ''}. Reports describe that check; verify before acting.` : 'Fleet watch state unavailable.'}</Text>
            {data?.fleet.available && data.fleet.findings.length === 0 && <Text style={muted}>No sent findings retained at the last check.</Text>}
            {unattached.map((f, i) => <Text key={i} style={muted}>{fleetNames[f.category]} · {(f.agentId ?? f.targetId)?.slice(0, 8) ?? 'unassigned'} · last sent {date(f.lastSentAt)}</Text>)}
        </View>
    </ScrollView>;
}
