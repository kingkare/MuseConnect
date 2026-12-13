# Web UI sources

MuseConnect vendors the public [beUI registry](https://beui.dev/r/registry.json) through the `@beui` namespace in [components.json](./components.json). The copied components and their transitive helpers live in `src/components/agents/`, `src/components/motion/` and `src/lib/`. They build locally; the browser does not fetch component source from the registry.

| Surface | Registry component |
| --- | --- |
| Conversation list and timeline | `ai-sidebar`, `message-bubble` |
| Composer and reply progress | `prompt-input`, `thinking-shimmer` |
| Decisions and live logs | `approval-card`, `agent-activity` |
| Feedback and controls | `animated-toast-stack`, `animated-badge`, `button-base`, `tabs`, `bouncy-accordion` |

The MuseConnect integrations add selection-only mode to AI Sidebar, attachment-only submission to Prompt Input, and server-defined actions, metadata and an expired state to Approval Card. When refreshing any of these components, preserve these integration points and the matching app usage. The beUI theme uses the semantic color variables in `src/index.css`.

The mobile drawers use [shadcn/ui Sheet](https://ui.shadcn.com/docs/components/sheet), with the local `cn` alias and a localized close label. beUI, shadcn/ui and Manrope license notices are served from [public/licenses/](./public/licenses/).

The light and dark semantic tokens use [Radix Colors](https://www.radix-ui.com/colors). Its [MIT license](./public/licenses/radix-colors.txt) ships with the console.

The embedded Compose login window loads [noVNC 1.7.0](https://github.com/novnc/noVNC/tree/v1.7.0) on demand. Its unmodified source is available at the linked tag under MPL 2.0. See [license notices](./public/licenses/novnc.txt).
