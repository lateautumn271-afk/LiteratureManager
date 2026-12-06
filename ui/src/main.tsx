import { createRoot } from "react-dom/client";
import "./styles/base.css";
import "./styles/app.css";
import App from "./App";

// `@xterm/xterm/css/xterm.css` used to be imported here, which put ~290 kB of
// terminal JS *and* its stylesheet on the first-paint critical path for every
// user — including the ones who never open the terminal. It now lives inside
// `components/TerminalDock.tsx`, which is a `React.lazy` chunk (Wave 11).

const host = document.getElementById("root");
if (!host) {
  throw new Error("missing #root");
}

createRoot(host).render(<App />);
