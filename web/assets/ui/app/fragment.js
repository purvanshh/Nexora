// The Nexora console as a client fragment: ui.js mounts it for [data-ui="app"].
import { mountConsole } from "../../../console.js";

export default function init(root) {
  mountConsole(root);
  return { destroy() {} };
}
