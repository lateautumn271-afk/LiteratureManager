import { createRoot } from "react-dom/client";
import "@xterm/xterm/css/xterm.css";
import "./styles/base.css";
import "./styles/app.css";
import App from "./App";

const host = document.getElementById("root");
if (!host) {
  throw new Error("missing #root");
}

createRoot(host).render(<App />);
