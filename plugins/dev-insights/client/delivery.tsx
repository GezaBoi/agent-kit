import { useRpc, type PluginScreenProps } from '@getpaseo/plugin/client';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useMemo, useState } from 'react';
import { Pressable, ScrollView, Text, TextInput, View, type TextStyle } from 'react-native';
import { reportRpc, dateSchema, type Report } from '../shared/report';
import { summarize, money, roleOrder, roleGroup } from '../shared/summary';
function today() {
    const date = new Date();
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
        .map(part => String(part).padStart(2, '0')).join('-');
}
function before(day: string, n: number) { const d = new Date(day + 'T00:00:00Z'); d.setUTCDate(d.getUTCDate() - n); return d.toISOString().slice(0, 10); }
export function DeliveryScreen({ theme, layout }: PluginScreenProps) {
    const colors = theme.colors;
    const [until] = useState(today);
    const [since, setSince] = useState(() => before(until, 6));
    const [range, setRange] = useState<'7d' | '30d' | 'custom'>('7d');
    const [draft, setDraft] = useState(since);
    const [project, setProject] = useState('all');
    const rpc = useRpc(reportRpc), client = useQueryClient();
    const key = (s: string, u: string) => ['dev-insights-report', s, u];
    const query = useQuery({ queryKey: key(since, until), queryFn: () => rpc({ since, until, refresh: false }), staleTime: 900000, retry: false, refetchOnWindowFocus: false });
    const refresh = useMutation({ mutationFn: ({ s, u }: {
            s: string;
            u: string;
        }) => rpc({ since: s, until: u, refresh: true }), onSuccess: (data, input) => client.setQueryData(key(input.s, input.u), data) });
    const report = query.data?.report;
    const data = useMemo(() => report ? summarize(report, project) : null, [report, project]);
    const palette = [colors.accent, colors.statusSuccess, colors.statusWarning, colors.statusDanger, colors.foregroundMuted, colors.foreground, colors.border];
    const text: TextStyle = { color: colors.foreground, fontSize: 14 };
    const muted: TextStyle = { color: colors.foregroundMuted, fontSize: 12 };
    const heading: TextStyle = { ...text, fontSize: 18, fontWeight: '600' };
    const card = { backgroundColor: colors.surface1, borderRadius: 12, padding: layout.compact ? 12 : 18, gap: 12 };
    const valid = dateSchema.safeParse(draft).success && draft <= until;
    const error = query.data?.error || (query.error || refresh.error ? 'Could not reach the report RPC. Last available data is shown when present.' : null);
    const button = (label: string, onPress: () => void, selected = false, disabled = false) => <Pressable key={label} accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ selected, disabled }} disabled={disabled} onPress={onPress} style={{ minHeight: 44, paddingHorizontal: 12, paddingVertical: 12, borderRadius: 8, justifyContent: 'center', backgroundColor: selected ? colors.accent : colors.surface2, opacity: disabled ? 0.5 : 1 }}><Text style={{ ...text, color: selected ? colors.accentForeground : colors.foreground }}>{label}</Text></Pressable>;
    const roleColor = (name: string) => palette[Math.max(0, roleOrder.indexOf(roleGroup(name))) % palette.length];
    const projectColor = (name: string) => palette[Math.max(0, data?.projects.indexOf(name) ?? 0) % palette.length];
    const stack = (parts: {
        name: string;
        cost: number;
    }[], total: number, color: (s: string) => string) => <View accessible accessibilityLabel={parts.map(p => `${p.name}: ${money(p.cost)}`).join(', ') || 'No spend'} style={{ height: 14, flexDirection: 'row', backgroundColor: colors.surface2, borderRadius: 4, overflow: 'hidden' }}>{parts.filter(p => p.cost > 0).map((p, i) => <View key={p.name + i} style={{ width: `${total ? 100 * p.cost / total : 0}%`, height: 14, backgroundColor: color(p.name) }}/>)}</View>;
    return <ScrollView style={{ flex: 1, backgroundColor: colors.surface0 }} contentContainerStyle={{ padding: layout.compact ? 12 : 24, gap: 16, paddingBottom: 40 }} keyboardShouldPersistTaps="handled">
  <Text style={{ ...heading, fontSize: layout.compact ? 22 : 28 }}>Delivery cost</Text>
  <Text style={muted}>List-price equivalents in USD, not billed amounts. Includes subscription usage at comparison rates.</Text>
  <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
   {(['7d', '30d', 'custom'] as const).map(r => button(r === 'custom' ? 'Custom since' : r, () => { setRange(r); if (r !== 'custom') {
        const s = before(until, r === '7d' ? 6 : 29);
        setSince(s);
        setDraft(s);
    } }, range === r))}
   {button(refresh.isPending ? 'Refreshing…' : 'Refresh', () => refresh.mutate({ s: since, u: until }), false, refresh.isPending || query.isFetching)}
  </View>
  {range === 'custom' && <View style={{ gap: 8 }}>
   <Text style={text}>Since (YYYY-MM-DD), through {until}</Text>
   <TextInput accessibilityLabel="Custom since date, YYYY-MM-DD" value={draft} onChangeText={setDraft} placeholder="YYYY-MM-DD" placeholderTextColor={colors.foregroundMuted} autoCapitalize="none" autoCorrect={false} maxLength={10} style={{ ...text, minHeight: 44, padding: 12, borderWidth: 1, borderColor: colors.border, borderRadius: 8, backgroundColor: colors.surface2 }}/>
   {!valid && <Text style={{ ...muted, color: colors.statusDanger }}>Enter a valid date on or before {until}.</Text>}
   {button('Apply date', () => setSince(draft), false, !valid)}
  </View>}
  <Text style={muted}>{since} to {until} · inclusive dates</Text>
  {query.isFetching && <Text accessibilityRole="text" style={muted}>Loading report. The first run can take up to two minutes.</Text>}
  {error && <View accessibilityRole="alert" style={card}><Text style={{ ...text, color: colors.statusDanger }}>{error}</Text><Text style={muted}>Last good data: {query.data?.fetchedAt ? new Date(query.data.fetchedAt).toLocaleString() : 'none for this range'}</Text></View>}
  {data && report && <>
   <View style={card}>
    <Text style={heading}>Project</Text>
    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>{button('All projects', () => setProject('all'), project === 'all')}{data.projects.map(p => button(p, () => setProject(p), project === p))}</View>
   </View>
   <View style={card}>
    <Text style={heading}>{money(data.total)} total</Text>
    <Text style={text}>{money(data.average)} daily average · {project === 'all' ? 'all projects' : project}</Text>
    <Text style={muted}>Updated {query.data?.fetchedAt ? new Date(query.data.fetchedAt).toLocaleString() : 'unknown'}</Text>
    {data.total === 0 && <Text style={muted}>No spend recorded for this selection.</Text>}
   </View>
   <View style={card}>
    <Text style={heading}>Daily spend by project</Text>
    <Text style={muted}>Bars share one scale. Each row is one calendar day.</Text>
    {data.days.map(d => <View key={d.day} style={{ gap: 4 }}>
     <View style={{ flexDirection: 'row', justifyContent: 'space-between', gap: 8 }}><Text style={muted}>{d.day}</Text><Text style={text}>{money(d.total)}</Text></View>
     <View style={{ width: `${100 * d.total / (data.maxDay || 1)}%` }}>{stack(d.projects, d.total, projectColor)}</View>
    </View>)}
    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 12 }}>{data.projects.filter(p => project === 'all' || p === project).map(p => <View key={p} style={{ flexDirection: 'row', gap: 6, alignItems: 'center' }}><View style={{ width: 10, height: 10, backgroundColor: projectColor(p) }}/><Text style={muted}>{p}</Text></View>)}</View>
   </View>
   <View style={card}>
    <Text style={heading}>Cost by role</Text>
    {data.roles.map(r => <View key={r.name} style={{ gap: 4 }}><Text style={text}>{r.name} · {money(r.cost)}</Text><View style={{ width: `${100 * r.cost / (data.maxRole || 1)}%` }}>{stack([r], r.cost, roleColor)}</View></View>)}
   </View>
   <View style={card}>
    <Text style={heading}>Top deliverables</Text>
    {data.deliverables.length === 0 && <Text style={muted}>No attributed deliverables.</Text>}
    {data.deliverables.slice(0, 15).map((d, i) => <View key={d.project + d.name + i} style={{ gap: 6, paddingVertical: 6 }}>
     <Text style={{ ...text, fontWeight: '600' }}>{d.name}</Text>
     <Text style={muted}>{d.project} · {money(d.totalCost)} · {d.agents===null?'agent count unavailable':`${d.agents} ${d.agents===1?'agent':'agents'}`}</Text>
     {stack(Object.entries(d.costByRole).map(([name, cost]) => ({ name, cost })), d.totalCost, roleColor)}
     <Text style={muted}>{Object.entries(d.costByRole).map(([name, cost]) => `${name} ${money(cost)}`).join(' · ')}</Text>
    </View>)}
   </View>
   <View style={card}>
    <Text style={heading}>Model mix</Text>
    <Text style={text}>Cheap-tier share: {data.cheapShare.toFixed(1)}% of spend</Text>
    <Text style={muted}>Matches the report: Luna, Sonnet and MiniMax model names.</Text>
    {data.models.map(m => <View key={m.name} style={{ gap: 4 }}><Text style={text}>{m.name} · {money(m.cost)} · {(data.total ? 100 * m.cost / data.total : 0).toFixed(1)}%</Text>{stack([{ name: m.name, cost: m.cost }], data.total, () => colors.accent)}</View>)}
   </View>
   <Coverage report={report} project={project} multiCost={data.multiCost} singleCost={data.singleCost} unknownAgentCost={data.unknownAgentCost} text={text} muted={muted} heading={heading} card={card}/>
  </>}
 </ScrollView>;
}
function Coverage({ report, project, multiCost, singleCost, unknownAgentCost, text, muted, heading, card }: {
    report: Report;
    project: string;
    multiCost: number;
    singleCost: number;
    unknownAgentCost:number;
    text: TextStyle;
    muted: TextStyle;
    heading: TextStyle;
    card: object;
}) {
    const c = report.coverage;
    return <View style={card}>
  <Text style={heading}>Coverage</Text>
  <Text style={text}>Role-labelled agents: {c?.explicitRoleAgentsPercent===undefined?'unavailable':c.explicitRoleAgentsPercent.toFixed(1)+'%'}</Text>
  <Text style={text}>Parent-linked agents: {c?.parentLinkedAgentsPercent===undefined?'unavailable':c.parentLinkedAgentsPercent.toFixed(1)+'%'}</Text>
  <Text style={text}>Unattributed: {c?.unattributedCost===undefined?'unavailable':money(c.unattributedCost)}</Text>
  <Text style={muted}>These three metrics cover all projects in the selected range. The report does not supply project-level label or parent coverage.</Text>
  <Text style={text}>Multi-agent deliverable cost: {money(multiCost)}</Text>
  <Text style={text}>Single-agent deliverable cost: {money(singleCost)}</Text>
  {unknownAgentCost>0&&<Text style={muted}>Deliverable cost with unavailable agent count: {money(unknownAgentCost)}</Text>}
  <Text style={muted}>Deliverable costs follow the {project === 'all' ? 'all projects' : project} filter. Single-agent roots can reflect missing parent links.</Text>
 </View>;
}
