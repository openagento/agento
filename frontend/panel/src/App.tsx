import { useEffect } from "react";
import { useComputedColorScheme } from "@mantine/core";
import { Notifications } from "@mantine/notifications";
import { PanelModulesProvider, QueryClientProvider, queryClient } from "@agento/api";
import { AgentoUiProvider } from "@agento/ui";
import { RouterProvider } from "react-router";
import { router } from "./router";
import { SessionDisplayFormat } from "./DisplayFormat";
import { SessionI18n } from "./I18n";
import { MODULES } from "./generated/registry";

/** agento-ui.css reads data-theme; Mantine reads its own attribute. Keep them equal on every page,
 *  the public ones (sign-in, reset, invitation) too. */
export function ThemeAttribute() {
  const scheme = useComputedColorScheme("light");
  useEffect(() => { document.documentElement.dataset.theme = scheme; }, [scheme]);
  return null;
}

export function App() {
  return (
    <AgentoUiProvider defaultColorScheme="auto">
      <ThemeAttribute />
      <Notifications />
      <QueryClientProvider client={queryClient}>
        <SessionI18n>
          <SessionDisplayFormat>
            <PanelModulesProvider modules={MODULES}>
              <RouterProvider router={router} />
            </PanelModulesProvider>
          </SessionDisplayFormat>
        </SessionI18n>
      </QueryClientProvider>
    </AgentoUiProvider>
  );
}
