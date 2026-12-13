import type { PluginClientContext, PluginSidebarItemProps } from '@getpaseo/plugin/client';
import { SidebarRow } from '@getpaseo/plugin/client/ui';
import { DeliveryScreen } from './client/delivery';
import { ProjectsScreen } from './client/projects';
function DeliveryItem({ currentScreen, openScreen }: PluginSidebarItemProps) {
    return <SidebarRow icon="ChartNoAxesCombined" active={currentScreen?.screenId === 'delivery-cost'} onPress={() => openScreen({ screenId: 'delivery-cost' })}/>;
}
function ProjectsItem({ currentScreen, openScreen }: PluginSidebarItemProps) {
    return <SidebarRow icon="FolderKanban" active={currentScreen?.screenId === 'projects'} onPress={() => openScreen({ screenId: 'projects' })}/>;
}
export default function contribute(client: PluginClientContext) {
    const screen = client.addScreen({ id: 'delivery-cost', title: 'Delivery cost', Component: DeliveryScreen });
    const sidebar = client.addSidebarHeaderItem({ id: 'delivery-cost', title: 'Delivery cost', Component: DeliveryItem });
    const projects = client.addScreen({ id: 'projects', title: 'Projects', Component: ProjectsScreen });
    const projectsSidebar = client.addSidebarHeaderItem({ id: 'projects', title: 'Projects', Component: ProjectsItem });
    return () => { projectsSidebar(); projects(); sidebar(); screen(); };
}
