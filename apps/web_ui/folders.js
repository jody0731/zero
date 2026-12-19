/* One server-backed folder picker for sessions, projects and the Workshop. */

import { bindFold } from "./layout.js";
import { look } from "./api.js";
import { actionButton } from "./controls.js";
import { actionDialog, el, folderName, state } from "./dom.js";
import { icon } from "./icons.js";

export function chooseWorkspace(initial, chosen) {
  const dialog = actionDialog("Choose workspace");
  dialog.classList.add("folder-dialog");
  const close = dialog.querySelector("button");
  close.textContent = "Cancel";
  const navigation = el("nav", "folder-navigation");
  navigation.setAttribute("aria-label", "Folder navigation");
  const home = el("button", "ghost", "Home");
  home.prepend(icon("home", 15));
  const up = el("button", "ghost", "Parent folder");
  up.prepend(icon("send", 15));
  navigation.append(home, up);
  dialog.querySelector(".dialog-head").append(navigation);
  const drives = el("nav", "folder-drives");
  drives.setAttribute("aria-label", "Drives");
  const current = el("nav", "folder-current");
  current.setAttribute("aria-label", "Current folder");
  const folders = el("div", "folder-list");
  const status = el("p", "error");
  status.setAttribute("role", "alert");
  const choose = el("button", "primary", "Use this folder");
  let selected = null;
  let version = 0;
  const show = async (path, after) => {
    const request = ++version;
    status.textContent = "";
    choose.disabled = true;
    if (!after) folders.replaceChildren(el("p", "sub", "Opening…"));
    try {
      const reply = await look("workspace/list", {
        ...(path ? { path } : {}), ...(after ? { after } : {}),
      });
      if (request !== version || !dialog.open) return;
      selected = reply.path;
      drives.replaceChildren();
      for (const path of reply.drives) {
        const drive = el("button", "ghost", path.slice(0, 2));
        drive.title = path;
        if (path.toLowerCase() === reply.breadcrumbs[0].path.toLowerCase()) {
          drive.setAttribute("aria-current", "true");
        }
        drive.addEventListener("click", () => show(path));
        drives.append(drive);
      }
      current.replaceChildren();
      reply.breadcrumbs.forEach(({ name, path }, index) => {
        const crumb = el("button", "ghost", name);
        crumb.title = path;
        crumb.disabled = path === selected;
        crumb.addEventListener("click", () => show(path));
        if (index) current.append(icon("chevron", 13));
        else crumb.setAttribute("aria-label", "Filesystem root");
        current.append(crumb);
      });
      current.scrollLeft = current.scrollWidth;
      up.disabled = !reply.parent;
      up.onclick = () => show(reply.parent);
      if (!after) folders.replaceChildren();
      for (const folder of reply.folders) {
        const button = actionButton("", () => show(folder.path), "folder-choice");
        button.append(icon("folder"), el("span", null, folder.name), icon("chevron", 15));
        folders.append(button);
      }
      if (reply.next_after) {
        const more = el("button", "ghost", "More folders");
        more.addEventListener("click", () => {
          more.remove();
          show(selected, reply.next_after);
        });
        folders.append(more);
      }
      if (!folders.children.length) folders.append(el("p", "sub", "No subfolders"));
      choose.disabled = false;
    } catch (error) {
      if (request === version) {
        selected = null;
        folders.replaceChildren();
        status.textContent = error.message;
      }
    }
  };
  home.addEventListener("click", () => show(null));
  const recent = bindFold(el("details", "recent-folders"), "recent-folders");
  recent.append(el("summary", null, "Recent workspaces"));
  for (const path of [...new Set(state.sessions.map((row) => row.workspace))]
    .filter(Boolean).slice(0, 5)) {
    const button = actionButton("", () => show(path), "ghost");
    button.append(icon("history", 15), el("span", null, folderName(path)), el("small", null, path));
    button.title = path;
    recent.append(button);
  }
  recent.hidden = recent.childElementCount === 1;
  choose.addEventListener("click", async () => {
    if (!selected) return;
    choose.disabled = true;
    try {
      await chosen(selected);
      dialog.close();
    } catch (error) {
      status.textContent = error.message;
      choose.disabled = false;
    }
  });
  const footer = el("div", "folder-footer");
  footer.append(close, choose);
  dialog.append(drives, current, folders, recent, status, footer);
  show(initial || null);
}
