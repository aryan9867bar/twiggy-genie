// Genie web app. No framework and no build step.
// Every piece of server text goes in with textContent, so restaurant data can never run as HTML.

const $ = (selector, root = document) => root.querySelector(selector);

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child != null));
  return node;
}

const rupees = (n) => "₹" + Number(n).toLocaleString("en-IN");
const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const STATUS = {
  PLACED: "Order placed", ACCEPTED: "Restaurant accepted", PREPARING: "Being prepared",
  OUT_FOR_DELIVERY: "Out for delivery", DELIVERED: "Delivered", CANCELLED: "Cancelled",
};

let profile = null;
let sessionId = null;
let busy = false;
const tracked = new Map(); // order id -> EventSource

async function api(path, options = {}) {
  const response = await fetch("/api" + path, {
    method: options.method || (options.body ? "POST" : "GET"),
    headers: options.body ? { "content-type": "application/json" } : {},
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => `${d.loc.at(-1)}: ${d.msg}`).join(". ") : "";
    throw new Error(data.error?.message || detail || "The server did not answer. Try again.");
  }
  return data;
}

// ---------- profile form (used for sign-up and for editing) ----------

function buildProfileFields(container) {
  container.append($("#profile-template").content.cloneNode(true));
  for (const name of ALLERGENS) {
    $("fieldset", container).append(
      el("label", {}, el("input", { type: "checkbox", name: "allergens", value: name }), name.replace("_", " "))
    );
  }
  const button = $(".locate", container);
  button.onclick = () => {
    navigator.geolocation?.getCurrentPosition(
      ({ coords }) => {
        container.dataset.lat = coords.latitude;
        container.dataset.lng = coords.longitude;
        button.textContent = "Location added";
      },
      () => { button.textContent = "Location not available. We will use the city centre."; }
    );
  };
  $("[name=city]", container).onchange = () => { delete container.dataset.lat; delete container.dataset.lng; };
}

function readProfile(form, container) {
  const data = new FormData(form);
  const out = {
    name: data.get("name") || null, city: data.get("city"), address: data.get("address") || null,
    diet: data.get("diet"), allergens: data.getAll("allergens"), budget: data.get("budget") ? Number(data.get("budget")) : null,
  };
  if (container.dataset.lat) { out.lat = Number(container.dataset.lat); out.lng = Number(container.dataset.lng); }
  return out;
}

// ---------- log in and sign up ----------

let signingUp = false;

function setAuthMode(signup) {
  signingUp = signup;
  document.querySelectorAll("[data-signup]").forEach((n) => { n.hidden = !signup; });
  document.querySelectorAll("[data-login]").forEach((n) => { n.hidden = signup; });
  $("#auth-title").textContent = $("#auth-submit").textContent = signup ? "Create account" : "Log in";
  $("#auth-switch").textContent = signup ? "Have an account? Log in" : "New here? Create an account";
  $("#auth-form [name=password]").autocomplete = signup ? "new-password" : "current-password";
}

async function authenticate(path, body) {
  $("#auth-form .error").textContent = "";
  try {
    profile = await api(path, { body });
    openApp();
  } catch (error) {
    $("#auth-form .error").textContent = error.message;
  }
}

$("#auth-form").onsubmit = (event) => {
  event.preventDefault();
  const form = event.target;
  const login = { email: form.email.value, password: form.password.value };
  if (!signingUp) return authenticate("/auth/login", login);
  authenticate("/auth/signup", { ...readProfile(form, $("#signup-profile")), ...login });
};
$("#auth-switch").onclick = () => setAuthMode(!signingUp);
document.querySelectorAll("[data-demo]").forEach((button) => {
  button.onclick = () => authenticate("/auth/login", { email: button.dataset.demo, password: "twiggy-demo" });
});
$("#logout").onclick = async () => { await api("/auth/logout", { method: "POST" }).catch(() => {}); location.reload(); };

// ---------- cart ticket ----------

function renderCart(cart) {
  const ticket = $("#ticket");
  if (!cart.items.length) {
    ticket.replaceChildren(
      el("h2", { textContent: "Your cart" }),
      el("p", { className: "sub empty", textContent: "Empty. Tell Genie what you feel like eating." })
    );
    return;
  }
  const change = (item, quantity) => async () => {
    try {
      renderCart(await api("/cart/items", { body: { dish_id: item.dish_id, quantity, mode: "set" } }));
    } catch (error) { addNotice(error.message); }
  };
  ticket.replaceChildren(
    el("h2", { textContent: cart.restaurant_name }),
    el("p", { className: "sub", textContent: `About ${cart.eta_minutes} min to you` }),
    el("ul", {}, ...cart.items.map((item) =>
      el("li", {},
        el("span", { className: `mark ${item.veg_type}`, title: item.veg_type }),
        el("span", { textContent: item.name }),
        el("span", { className: "price", textContent: rupees(item.line_total) }),
        el("span", { className: "qty" },
          el("button", { textContent: "−", ariaLabel: `One less ${item.name}`, onclick: change(item, item.quantity - 1) }),
          String(item.quantity),
          el("button", { textContent: "+", ariaLabel: `One more ${item.name}`, onclick: change(item, item.quantity + 1) })
        )
      )
    )),
    el("p", { className: "total" }, el("span", { textContent: "Total" }), el("span", { textContent: rupees(cart.total) })),
    ...(cart.over_budget ? [el("p", { className: "warn", textContent: `Above your usual budget of ${rupees(cart.budget)}` })] : []),
    el("p", { className: "sub", textContent: "No extra fees" })
  );
}

// ---------- orders, live ----------

function renderOrder(order) {
  let card = document.getElementById(order.order_id);
  if (!card) {
    card = el("div", { id: order.order_id, className: "order" });
    $("#orders").prepend(card);
  }
  const reached = order.lifecycle.indexOf(order.status);
  card.replaceChildren(
    el("strong", { textContent: STATUS[order.status] }),
    el("div", { textContent: `${order.restaurant_name}, ${rupees(order.total)}` }),
    el("div", { className: "steps" }, ...order.lifecycle.map((_, i) => el("i", { className: i <= reached ? "done" : "" }))),
    el("div", { className: "row" },
      el("span", { textContent: order.order_id }),
      order.can_cancel ? el("button", { textContent: "Cancel order", onclick: async () => {
        try { renderOrder(await api(`/orders/${order.order_id}/cancel`, { method: "POST" })); }
        catch (error) { addNotice(error.message); }
      } }) : null
    )
  );
}

function track(order) {
  renderOrder(order);
  if (tracked.has(order.order_id) || ["DELIVERED", "CANCELLED"].includes(order.status)) return;
  const source = new EventSource(`/api/orders/${order.order_id}/events`);
  tracked.set(order.order_id, source);
  let last = order.status;
  source.onmessage = (message) => {
    const now = JSON.parse(message.data);
    renderOrder(now);
    if (now.status !== last) {
      last = now.status;
      const text = `${STATUS[now.status]}: your order from ${now.restaurant_name}.`;
      addMessage(el("p", { className: "update", textContent: text }));
      speak(text);
    }
    if (["DELIVERED", "CANCELLED"].includes(now.status)) source.close();
  };
}

// ---------- chat ----------

function addMessage(node) {
  $("#messages").append(node);
  node.scrollIntoView({ block: "end" });
  return node;
}
const addNotice = (text) => addMessage(el("p", { className: "notice", textContent: text }));

async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true;
  $("#send").disabled = true;
  $("#message").value = "";
  $("#chips").replaceChildren();
  document.querySelectorAll(".confirm").forEach((n) => n.remove());
  addMessage(el("div", { className: "me" }, el("p", { textContent: text })));

  const steps = el("ol");
  const summary = el("summary", { textContent: "Working" });
  const trace = el("details", { className: "trace", hidden: true }, summary, steps);
  const say = el("p", { className: "say" });
  const reply = addMessage(el("div", { className: "genie" }, trace, say));
  const lines = {};

  const handle = (event) => {
    if (event.type === "session") sessionId = event.session_id;
    if (event.type === "tool_call") {
      trace.hidden = false;
      const args = Object.entries(event.args).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join(", ");
      lines[event.id] = el("li", {}, el("code", { textContent: `${event.name}(${args})` }));
      steps.append(lines[event.id]);
      summary.textContent = event.name.replaceAll("_", " ");
    }
    if (event.type === "tool_result") {
      lines[event.id].append(el("div", { className: event.ok ? "" : "bad", textContent: `${event.summary} (${event.ms} ms)` }));
    }
    if (event.type === "text") say.textContent = (say.textContent + event.text).trimStart();
    if (event.type === "notice") {
      say.textContent = "";
      reply.insertBefore(el("p", { className: "notice", textContent: event.text }), say);
    }
    if (event.type === "cart") renderCart(event.cart);
    if (event.type === "order") track(event.order);
    if (event.type === "done") {
      summary.textContent = `${event.tool_calls} tool ${event.tool_calls === 1 ? "call" : "calls"} in ${(event.ms / 1000).toFixed(1)} s`;
    }
    reply.scrollIntoView({ block: "end" });
  };

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ message: text, session_id: sessionId }),
    });
    if (response.status === 401) return location.reload();
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error?.message || "The server did not answer.");
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const blocks = buffer.split("\n\n");
      buffer = blocks.pop();
      for (const block of blocks) if (block.startsWith("data: ")) handle(JSON.parse(block.slice(6)));
    }
    if (/say yes/i.test(say.textContent)) {
      reply.append(el("div", { className: "confirm" },
        el("button", { className: "primary", textContent: "Yes, place it", onclick: () => send("yes") }),
        el("button", { textContent: "Not yet", onclick: () => send("no") })
      ));
      reply.scrollIntoView({ block: "end" });
    }
    speak(say.textContent);
  } catch (error) {
    say.textContent = `${error.message || "Connection lost."} Nothing was ordered. Check your cart and try again.`;
  } finally {
    busy = false;
    $("#send").disabled = false;
    $("#message").focus({ preventScroll: true });
  }
}
$("#composer").onsubmit = (event) => { event.preventDefault(); send($("#message").value); };

// ---------- voice ----------

const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (Recognition) {
  const recognition = new Recognition();
  recognition.lang = "en-IN"; // also writes common Hinglish words in Latin letters
  recognition.interimResults = true;
  let listening = false;
  recognition.onstart = () => { listening = true; $("#mic").classList.add("on"); };
  recognition.onend = () => { listening = false; $("#mic").classList.remove("on"); };
  recognition.onerror = (event) => {
    if (event.error === "not-allowed") addNotice("Allow microphone access in your browser to speak your order.");
  };
  recognition.onresult = (event) => {
    const result = event.results[event.results.length - 1];
    $("#message").value = result[0].transcript;
    if (result.isFinal) { $("#speak").checked = true; send(result[0].transcript); }
  };
  $("#mic").onclick = () => (listening ? recognition.stop() : recognition.start());
} else {
  $("#mic").hidden = true;
}

function speak(text) {
  if (!$("#speak").checked || !window.speechSynthesis) return;
  speechSynthesis.cancel();
  const speech = new SpeechSynthesisUtterance(text.replaceAll("₹", "rupees ").replaceAll("×", ""));
  speech.lang = "en-IN";
  speechSynthesis.speak(speech);
}
$("#speak").onchange = () => window.speechSynthesis?.cancel();

// ---------- dialogs ----------

document.querySelectorAll("dialog .close").forEach((b) => { b.onclick = () => b.closest("dialog").close(); });

$("#open-profile").onclick = () => {
  const form = $("#profile-form");
  for (const key of ["name", "city", "address", "diet", "budget"]) form.elements[key].value = profile[key] ?? "";
  form.querySelectorAll("[name=allergens]").forEach((box) => { box.checked = profile.allergens.includes(box.value); });
  $("#profile-dialog").showModal();
};
$("#profile-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = readProfile(form, $("#profile-fields"));
  // Keep allergens that have no checkbox, and an exact location that has not changed.
  body.allergens.push(...profile.allergens.filter((a) => !ALLERGENS.includes(a)));
  if (body.lat == null && body.city === profile.city) { body.lat = profile.lat; body.lng = profile.lng; }
  try {
    profile = await api("/profile", { method: "PUT", body });
    $("#profile-dialog").close();
    showWho();
    renderCart(await api("/cart"));
  } catch (error) { $(".error", form).textContent = error.message; }
};

$("#open-connect").onclick = () => {
  $("#mcp-url").textContent = location.origin + "/mcp";
  $("#token-box").hidden = true;
  $("#connect-dialog").showModal();
};
$("#make-token").onclick = async () => {
  const { token } = await api("/mcp-token", { method: "POST" });
  const config = { mcpServers: { twiggy: { command: "npx", args: ["-y", "mcp-remote", location.origin + "/mcp", "--header", `Authorization: Bearer ${token}`] } } };
  $("#mcp-config").textContent = JSON.stringify(config, null, 2);
  $("#token-box").hidden = false;
};
$("#copy-config").onclick = async () => {
  await navigator.clipboard.writeText($("#mcp-config").textContent);
  $("#copy-config").textContent = "Copied";
};

// ---------- start ----------

function showWho() {
  const diet = { veg: "vegetarian", jain: "Jain", eggetarian: "eggetarian", nonveg: "non-vegetarian" }[profile.diet];
  const avoids = profile.allergens.length ? `, no ${profile.allergens.join(", ").replaceAll("_", " ")}` : "";
  $("#who").textContent = `${profile.name}, ${diet}${avoids}. Delivering to ${profile.address}`;
}

async function openApp() {
  $("#welcome").hidden = true;
  $("#app").hidden = false;
  showWho();
  addMessage(el("div", { className: "genie" }, el("p", {
    className: "say",
    textContent: `Hi ${profile.name}. What would you like to eat? I only suggest food that fits your profile, and I order only after you say yes.`,
  })));
  const [cart, orders, ideas] = await Promise.all([api("/cart"), api("/orders"), api("/suggestions")]);
  renderCart(cart);
  orders.filter((o) => !["DELIVERED", "CANCELLED"].includes(o.status)).reverse().forEach(track);
  const chips = ideas.dishes.map((d) => d.name.split(" (")[0]);
  const texts = [...new Set(chips), "Something spicy under ₹300"];
  if (ideas.usual) texts.unshift("My usual");
  $("#chips").replaceChildren(...texts.map((text) => el("button", { textContent: text, onclick: () => send(text) })));
}

buildProfileFields($("#signup-profile"));
buildProfileFields($("#profile-fields"));
setAuthMode(false);
api("/profile").then((data) => { profile = data; openApp(); }).catch(() => { $("#welcome").hidden = false; });
