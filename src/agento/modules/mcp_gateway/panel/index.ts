// The mcp_gateway module's panel screens (AG-10). Metadata only: the screens load lazily.
// The probe answers 403 without the `mcp_gateway` leaf, so the entry is hidden.
import type { PanelModule } from "@agento/api";

const mcpGateway: PanelModule = {
  contractVersion: 1,
  id: "mcp_gateway",
  availability: { probe: "/api/mcp_gateway/connectors" },
  toolsetAction: { label: "Refresh tools", prefix: "connector_", api: "/api/mcp_gateway/connectors/by/{key}/sync" },
  routes: [
    { path: "/connectors", nav: "Connectors", icon: "plug", group: "admin", load: () => import("./ConnectorsPage.tsx") },
    { path: "/connectors/:id", load: () => import("./ConnectorForm.tsx") },
  ],
};

export default mcpGateway;
