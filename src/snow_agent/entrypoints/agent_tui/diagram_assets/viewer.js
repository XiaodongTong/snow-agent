"use strict";

const $ = id => document.getElementById(id);
const canvas = $("canvas");
const drawing = $("drawing");
const source = $("source").textContent;
let dark = matchMedia("(prefers-color-scheme: dark)").matches;
let zoom = 1, x = 0, y = 0, width = 0, height = 0;
let drag, noticeTimer, renderId = 0;

function notify(text) {
  clearTimeout(noticeTimer);
  $("notice").textContent = text;
  $("notice").hidden = false;
  noticeTimer = setTimeout(() => $("notice").hidden = true, 2300);
}

function position() {
  drawing.style.transform = "translate(" + x + "px," + y + "px) scale(" + zoom + ")";
  $("scale").textContent = Math.round(zoom * 100) + "%";
}

function fit() {
  if (!width) return;
  const w = canvas.clientWidth, h = Math.max(1, canvas.clientHeight - 70);
  zoom = Math.min(1.6, w * .88 / width, h * .86 / height);
  x = (w - width * zoom) / 2;
  y = (h - height * zoom) / 2;
  position();
}

function magnify(next, cx = canvas.clientWidth / 2, cy = (canvas.clientHeight - 70) / 2) {
  next = Math.min(12, Math.max(.01, next));
  x = cx - (cx - x) * next / zoom;
  y = cy - (cy - y) * next / zoom;
  zoom = next;
  position();
}

new ResizeObserver(fit).observe(canvas);
$("fit").onclick = fit;
$("scale").onclick = () => magnify(1);
$("in").onclick = () => magnify(zoom * 1.25);
$("out").onclick = () => magnify(zoom / 1.25);
$("full").hidden = !document.fullscreenEnabled;
$("full").onclick = () => {
  const action = document.fullscreenElement ? document.exitFullscreen()
    : document.documentElement.requestFullscreen();
  action.catch(() => notify("Fullscreen unavailable"));
};
canvas.onwheel = event => {
  if (!width || event.target.closest("#tools")) return;
  event.preventDefault();
  const rect = canvas.getBoundingClientRect();
  magnify(zoom * Math.exp(-event.deltaY * .002), event.clientX - rect.x, event.clientY - rect.y);
};
canvas.onpointerdown = event => {
  if (!width || event.button || event.target.closest("#tools")) return;
  canvas.setPointerCapture(event.pointerId);
  drag = {id: event.pointerId, x: event.clientX - x, y: event.clientY - y};
};
canvas.onpointermove = event => {
  if (drag?.id !== event.pointerId) return;
  x = event.clientX - drag.x;
  y = event.clientY - drag.y;
  position();
};
canvas.onlostpointercapture = () => drag = null;

function toggle(button, target, visible) {
  $(button).setAttribute("aria-expanded", String(visible));
  $(target).hidden = !visible;
}
$("sourceBtn").onclick = () => toggle("sourceBtn", "panel", $("panel").hidden);
$("close").onclick = () => toggle("sourceBtn", "panel", false);
$("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText(source);
    notify("Source copied");
  } catch {
    const selection = getSelection();
    selection.selectAllChildren($("source"));
    notify("Source selected · Use your copy shortcut");
  }
};
$("exportBtn").onclick = () => toggle("exportBtn", "exports", $("exports").hidden);
document.addEventListener("click", event => {
  if (!event.target.closest("#exportBtn")) toggle("exportBtn", "exports", false);
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    if (!$("exports").hidden) toggle("exportBtn", "exports", false);
    else toggle("sourceBtn", "panel", false);
  }
});

function download(blob, extension) {
  const link = document.createElement("a");
  link.download = "snow-diagram." + extension;
  link.href = URL.createObjectURL(blob);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

function serialize() {
  const svg = drawing.firstElementChild.cloneNode(true);
  svg.style.maxWidth = "none";
  return new XMLSerializer().serializeToString(svg);
}
$("svg").onclick = () => download(new Blob([serialize()], {type: "image/svg+xml"}), "svg");
$("png").onclick = async () => {
  try {
    const image = new Image();
    image.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(serialize());
    await image.decode();
    const bitmap = document.createElement("canvas");
    const ratio = Math.min(3, 8192 / Math.max(image.width, image.height),
      Math.sqrt(16000000 / (image.width * image.height)));
    bitmap.width = Math.ceil(image.width * ratio);
    bitmap.height = Math.ceil(image.height * ratio);
    const ctx = bitmap.getContext("2d");
    ctx.fillStyle = dark ? "#111823" : "#ffffff";
    ctx.fillRect(0, 0, bitmap.width, bitmap.height);
    ctx.drawImage(image, 0, 0, bitmap.width, bitmap.height);
    bitmap.toBlob(blob => blob ? download(blob, "png") : notify("PNG unavailable · Try SVG"));
  } catch {
    notify("PNG unavailable · Try SVG");
  }
};

async function render() {
  const id = ++renderId;
  document.documentElement.classList.toggle("dark", dark);
  $("exportBtn").disabled = true;
  try {
    if (!window.mermaid) throw Error("Missing Mermaid script. Reopen this conversation in Snow.");
    mermaid.initialize({
      startOnLoad: false, securityLevel: "stricter", htmlLabels: false,
      theme: dark ? "dark" : "base",
      themeVariables: {
        fontFamily: 'system-ui, sans-serif',
        primaryColor: dark ? "#233550" : "#edf4ff",
        primaryTextColor: dark ? "#edf4ff" : "#183253",
        primaryBorderColor: dark ? "#7396ce" : "#7da2df",
        lineColor: dark ? "#91a6c7" : "#647e9e"
      },
      flowchart: {curve: "basis", nodeSpacing: 44, rankSpacing: 62}
    });
    const result = await mermaid.render("snowGraph", source);
    if (id !== renderId) return;
    const doc = new DOMParser().parseFromString(result.svg, "image/svg+xml");
    const svg = doc.documentElement;
    if (svg.localName !== "svg") throw Error("Could not read the generated SVG.");
    const box = svg.viewBox.baseVal;
    if (!box.width || !box.height) throw Error("Empty diagram.");
    width = box.width;
    height = box.height;
    svg.setAttribute("width", width);
    svg.setAttribute("height", height);
    drawing.replaceChildren(svg);
    const type = mermaid.detectType(source).replace(/-v\d+$/, "");
    const names = {er: "ER diagram", sequence: "Sequence diagram", gitGraph: "Git graph"};
    const name = names[type] || type.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/Diagram$/, "diagram");
    $("kind").textContent = name.charAt(0).toUpperCase() + name.slice(1);
    document.title = $("kind").textContent + " · Snow";
    $("tools").hidden = false;
    $("exportBtn").disabled = false;
    $("error").hidden = true;
    fit();
  } catch (error) {
    if (id !== renderId) return;
    drawing.replaceChildren();
    width = 0;
    $("tools").hidden = true;
    $("error").textContent = "Couldn’t render this diagram\n\n" + (error.shortMessage || error.message);
    $("error").hidden = false;
    toggle("sourceBtn", "panel", true);
  }
}
$("theme").onclick = () => { dark = !dark; render(); };
render();
