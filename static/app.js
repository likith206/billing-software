const state = {
  company: {},
  groups: [],
  items: [],
  waiters: [],
  tables: [],
  paymentModes: [],
  cart: [],
  nextBillNo: 1,
  selectedSuggestIdx: -1,
  isDayClosed: false,
  closedInfo: null,
  session: null,
  users: [],
  backups: [],
  lastSavedBill: null,
  token: (localStorage.removeItem("udupi_token"), sessionStorage.getItem("udupi_token") || ""),
  csrfToken: sessionStorage.getItem("udupi_csrf_token") || "",
};

const fmt = (n) => Number(n || 0).toFixed(2);

function isAdmin() {
  return !!(state.session && state.session.role === "admin");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 2200);
}

async function api(url, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) headers["X-Auth-Token"] = state.token;
  if (state.csrfToken && ["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    headers["X-CSRF-Token"] = state.csrfToken;
  }
  const res = await fetch(url, {
    ...options,
    method,
    headers,
  });
  if (res.status === 401) {
    sessionStorage.removeItem("udupi_token");
    sessionStorage.removeItem("udupi_csrf_token");
    window.location.replace("/login.html");
    throw new Error("Session expired");
  }
  const data = await res.json();
  if (res.status === 403 && data && data.must_change_password) {
    window.location.replace("/login.html");
    throw new Error(data.error || "Password change required");
  }
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

function updateClock() {
  document.getElementById("liveClock").textContent = new Date().toLocaleString();
}
setInterval(updateClock, 1000);

async function bootstrap() {
  const data = await api("/api/bootstrap");
  state.company = data.company;
  state.groups = data.groups;
  state.items = data.items;
  state.waiters = data.waiters;
  state.tables = data.tables;
  state.paymentModes = data.payment_modes;
  state.nextBillNo = data.next_bill_no;
  state.isDayClosed = !!data.is_day_closed;
  state.closedInfo = data.closed_info || null;
  state.session = data.session || null;
  if (state.session && state.session.csrf_token) {
    state.csrfToken = state.session.csrf_token;
    sessionStorage.setItem("udupi_csrf_token", state.csrfToken);
  }
  state.users = data.users || [];

  document.getElementById("currentUser").textContent = state.session ? state.session.username : "NOT LOGGED IN";
  document.getElementById("currentRole").textContent = state.session ? state.session.role.toUpperCase() : "--";

  document.getElementById("brandTitle").textContent =
    `TARGET RBS :: ${(state.company.name || "UDUPI GARDENIA").toUpperCase()}`;
  document.getElementById("nextBillNo").textContent = state.nextBillNo;
  document.getElementById("todayBills").textContent = data.today.paid_bills || 0;
  document.getElementById("todaySales").textContent = fmt(
    (data.today.gross_sales || 0) - (data.today.refund_amt || 0)
  );

  renderSelectors();
  renderRefCodeList();
  renderItemsTable();
  populateCompanyForm();
  renderSetupLists();
  applyRoleState();
  applyDayLockState();
}

function applyRoleState() {
  const admin = isAdmin();
  ["reports", "setup", "close"].forEach((v) => {
    const btn = document.querySelector(`.fkey[data-view="${v}"]`);
    if (btn) btn.classList.toggle("hidden", !admin);
  });
  const itemFormBox = document.getElementById("itemFormBox");
  if (itemFormBox) itemFormBox.classList.toggle("hidden", !admin);
}

function applyDayLockState() {
  if (!state.session) {
    window.location.replace("/login.html");
    return;
  }
  const banner = document.getElementById("dayClosedBanner");
  const appScreen = document.getElementById("appScreen");
  appScreen.classList.remove("hidden");

  if (state.isDayClosed) {
    const unlockAt = (state.closedInfo && state.closedInfo.unlock_at) ? state.closedInfo.unlock_at : "05:00 AM";
    banner.textContent = `DAILY SALES CLOSED — BILLING LOCKED UNTIL ${unlockAt} (5:00 AM)`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  const locked = state.isDayClosed;
  ["entryQty", "entryNamePreview", "entryCode", "addLineBtn", "kotBtn", "saveBillBtn"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = locked;
  });
}

function renderSelectors() {
  document.getElementById("tableSelect").innerHTML =
    `<option value="">--</option>` +
    state.tables.map((t) => `<option value="${t.table_no}">${t.table_no}</option>`).join("");

  document.getElementById("waiterSelect").innerHTML =
    `<option value="">--</option>` +
    state.waiters.map((w) => `<option value="${w.name}">${w.code}:${w.name}</option>`).join("");

  document.getElementById("paymentSelect").innerHTML =
    state.paymentModes.map((p) => `<option value="${p.name}">${p.name.toUpperCase()}</option>`).join("");

  document.getElementById("itemGroup").innerHTML =
    state.groups.map((g) => `<option value="${g.id}">${g.name}</option>`).join("");

  const repCat = document.getElementById("repCategory");
  if (repCat) {
    repCat.innerHTML =
      `<option value="ALL">ALL CATEGORIES</option>` +
      state.groups.map((g) => `<option value="${g.id}">${g.name}</option>`).join("");
  }
  const refCat = document.getElementById("refCategory");
  if (refCat) {
    const prev = refCat.value || "ALL";
    refCat.innerHTML =
      `<option value="ALL">ALL CATEGORIES (${state.items.length})</option>` +
      state.groups.map((g) => `<option value="${g.id}">${g.name}</option>`).join("");
    refCat.value = prev;
  }
}

state.expandedGroups = state.expandedGroups || {};

function renderRefCodeList() {
  const q = document.getElementById("refFilter").value.trim().toLowerCase();
  const catId = document.getElementById("refCategory") ? document.getElementById("refCategory").value : "ALL";
  const tbody = document.getElementById("refCodeBody");
  const filtered = state.items.filter((i) => {
    const matchCat = catId === "ALL" || String(i.group_id) === String(catId);
    const matchQ =
      !q ||
      i.code.toLowerCase().includes(q) ||
      i.name.toLowerCase().includes(q) ||
      (i.group_name || "").toLowerCase().includes(q);
    return matchCat && matchQ;
  });
  let lastGroup = null;
  const rows = [];
  for (const i of filtered) {
    const grp = i.group_name || "General";
    const isExpanded = !!q || catId !== "ALL" || !!state.expandedGroups[grp];
    if (grp !== lastGroup) {
      lastGroup = grp;
      const arrow = isExpanded ? "▼" : "▶";
      const hdrStyle = isExpanded
        ? "background:#15803d;color:#ffffff;font-weight:700;text-align:left;border:1px solid #22c55e;"
        : "background:#000000;color:#22c55e;font-weight:700;text-align:left;border:1px solid #22c55e;";
      rows.push(
        `<tr class="grp-toggle" data-grp="${grp}" style="cursor:pointer;"><td colspan="3" style="${hdrStyle}">${arrow} ${grp.toUpperCase()}</td></tr>`
      );
    }
    if (isExpanded) {
      rows.push(`
        <tr class="ref-row ${i.is_blocked ? "blocked" : ""}" data-id="${i.id}">
          <td><strong>${i.code}</strong></td>
          <td>${i.name}</td>
          <td class="num">${i.is_blocked ? "BLK" : fmt(i.price)}</td>
        </tr>`);
    }
  }
  tbody.innerHTML = rows.join("");
  tbody.querySelectorAll(".grp-toggle").forEach((hdr) => {
    hdr.onclick = () => {
      const g = hdr.dataset.grp;
      state.expandedGroups[g] = !state.expandedGroups[g];
      renderRefCodeList();
    };
  });
  tbody.querySelectorAll(".ref-row:not(.blocked)").forEach((row) => {
    row.onclick = () => {
      const it = state.items.find((x) => x.id === Number(row.dataset.id));
      if (it) {
        addItemToCart(it, 1);
        document.getElementById("entryCode").focus();
      }
    };
  });
}

function addItemToCart(item, qty) {
  if (!item || item.is_blocked) return showToast("Item is blocked or invalid!");
  const q = Math.max(1, Number(qty) || 1);
  const existing = state.cart.find((c) => c.item_id === item.id);
  if (existing) {
    existing.qty += q;
  } else {
    state.cart.push({
      item_id: item.id,
      code: item.code,
      name: item.name,
      rate: Number(item.price),
      tax_rate: Number(item.tax_rate),
      qty: q,
    });
  }
  renderCart();
}

function calculateTotals() {
  const discPct = Number(document.getElementById("discountPct").value || 0);
  const subtotal = state.cart.reduce((s, c) => s + c.rate * c.qty, 0);
  const discAmt = subtotal * (discPct / 100);
  const rawTotal = subtotal - discAmt;
  const total = Math.round(rawTotal);
  const roundOff = total - rawTotal;
  return { subtotal, discPct, discAmt, roundOff, total };
}

function renderCart() {
  const tbody = document.getElementById("cartBody");
  if (state.cart.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:#ffffff;padding:24px;">ENTER ITEM CODE ABOVE TO BEGIN BILLING</td></tr>`;
  } else {
    tbody.innerHTML = state.cart
      .map(
        (c, idx) => `
        <tr>
          <td>${idx + 1}</td>
          <td><strong>${c.code}</strong></td>
          <td>${c.name}</td>
          <td class="num"><input type="number" class="qty-inline" min="1" value="${c.qty}" onchange="setLineQty(${idx}, this.value)" /></td>
          <td class="num">${fmt(c.rate)}</td>
          <td class="num"><strong>${fmt(c.rate * c.qty)}</strong></td>
          <td><button class="dos-btn danger sm" onclick="removeLine(${idx})">X</button></td>
        </tr>`
      )
      .join("");
  }
  const t = calculateTotals();
  document.getElementById("cartSubtotal").textContent = fmt(t.subtotal);
  document.getElementById("cartRoundOff").textContent = fmt(t.roundOff);
  document.getElementById("cartTotal").textContent = fmt(t.total);
}

window.setLineQty = (idx, val) => {
  const q = Number(val);
  if (q <= 0) state.cart.splice(idx, 1);
  else state.cart[idx].qty = q;
  renderCart();
};

window.removeLine = (idx) => {
  state.cart.splice(idx, 1);
  renderCart();
  document.getElementById("entryCode").focus();
};

function clearEntryInputs() {
  document.getElementById("entryCode").value = "";
  document.getElementById("entryNamePreview").value = "";
  document.getElementById("entryRatePreview").value = "0.00";
  document.getElementById("entryQty").value = "1";
  document.getElementById("codeSuggest").classList.add("hidden");
  const qtyEl = document.getElementById("entryQty");
  qtyEl.focus();
  qtyEl.select();
}

function commitEntry() {
  const code = document.getElementById("entryCode").value.trim().toLowerCase();
  const qty = Number(document.getElementById("entryQty").value || 1);
  const item = state.items.find((i) => i.code.toLowerCase() === code && !i.is_blocked);
  if (!item) {
    showToast(`Unknown or blocked code: ${code}`);
    document.getElementById("entryCode").select();
    return;
  }
  addItemToCart(item, qty);
  clearEntryInputs();
}

function formatReceipt(bill, items) {
  const pad = (s, n) => String(s).slice(0, n).padEnd(n, " ");
  const rpad = (s, n) => String(s).slice(0, n).padStart(n, " ");
  const center = (s) => {
    const str = String(s || "").slice(0, 40);
    return " ".repeat(Math.max(0, Math.floor((40 - str.length) / 2))) + str;
  };
  const lines = [
    center(state.company.name || "Udupi Gardenia"),
    state.company.tagline ? center(state.company.tagline) : null,
    state.company.address ? center(state.company.address) : null,
    state.company.gstin ? center(`GSTIN: ${state.company.gstin}`) : null,
    "----------------------------------------",
    `Bill No: ${bill.bill_no}   Date: ${bill.bill_date}`,
    `Time   : ${bill.bill_time}  Type: ${bill.order_type}`,
    bill.table_no || bill.waiter_name
      ? `Table  : ${bill.table_no || "-"}   Waiter: ${bill.waiter_name || "-"}`
      : null,
    "----------------------------------------",
    "Item                 Qty   Rate   Amount",
    "----------------------------------------",
    ...items.map(
      (it) =>
        `${pad(it.item_name, 20)} ${rpad(it.qty, 3)} ${rpad(Number(it.rate).toFixed(0), 6)} ${rpad((it.qty * it.rate).toFixed(2), 8)}`
    ),
    "----------------------------------------",
    `${pad("Subtotal", 28)} ${rpad(fmt(bill.subtotal), 11)}`,
    Number(bill.discount_amt) > 0
      ? `${pad(`Discount (${bill.discount_pct}%)`, 28)} ${rpad("-" + fmt(bill.discount_amt), 11)}`
      : null,
    `${pad("Round Off", 28)} ${rpad(fmt(bill.round_off), 11)}`,
    "========================================",
    `${pad(`NET TOTAL (${bill.payment_mode})`, 28)} ${rpad(fmt(bill.total_amt), 11)}`,
    "========================================",
    center(state.company.receipt_footer || "Thank you! Visit Again!"),
  ].filter(Boolean);
  return lines.join("\n");
}

function populateReceiptModal(title, text, showQr = false) {
  document.getElementById("modalTitle").textContent = title;
  const preview = document.getElementById("receiptPreview");
  preview.textContent = text;
  preview.classList.toggle("hidden", !text);
  const qrBox = document.getElementById("receiptQrBox");
  const qrImg = document.getElementById("receiptQrImg");
  if (showQr && state.company.payment_qr) {
    qrImg.src = state.company.payment_qr;
    qrBox.classList.remove("hidden");
  } else {
    qrBox.classList.add("hidden");
  }
}

function openReceiptModal(title, text, showQr = false) {
  populateReceiptModal(title, text, showQr);
  document.getElementById("receiptModal").classList.remove("hidden");
}

async function printReceiptDirect(title, text, showQr = false) {
  const configured = state.company ? state.company.thermal_printer : "";
  const effectivePrinter =
    configured === "__BROWSER__"
      ? ""
      : configured || (state.company && state.company.auto_thermal_printer) || "";
  if (effectivePrinter && text) {
    try {
      await api("/api/print/raw", {
        method: "POST",
        body: JSON.stringify({ text, printer_name: effectivePrinter }),
      });
      document.getElementById("entryCode")?.focus();
      return;
    } catch (e) {
      showToast(`Direct print failed (${e.message}), using browser print`);
    }
  }
  const modal = document.getElementById("receiptModal");
  populateReceiptModal(title, text, showQr);
  modal.classList.add("hidden", "print-ready");
  const cleanup = () => {
    modal.classList.remove("print-ready");
    document.getElementById("entryCode")?.focus();
  };
  window.addEventListener("afterprint", cleanup, { once: true });
  setTimeout(() => {
    window.print();
    setTimeout(cleanup, 500);
  }, 50);
}

async function saveBill(andPrint = false) {
  if (state.isDayClosed) return showToast(`Daily sales closed! Billing locked until ${state.closedInfo?.unlock_at || "4 hours after closing"}.`);
  if (state.cart.length === 0) return showToast("No items in bill!");
  const payload = {
    order_type: document.getElementById("orderType").value,
    table_no: document.getElementById("tableSelect").value,
    waiter_name: document.getElementById("waiterSelect").value,
    payment_mode: document.getElementById("paymentSelect").value,
    discount_pct: Number(document.getElementById("discountPct").value || 0),
    items: state.cart,
  };
  const data = await api("/api/bills", { method: "POST", body: JSON.stringify(payload) });
  state.lastSavedBill = data;
  state.cart = [];
  document.getElementById("discountPct").value = 0;
  renderCart();
  await bootstrap();
  if (andPrint) {
    printReceiptDirect(`BILL #${data.bill.bill_no}`, formatReceipt(data.bill, data.items), true);
    showToast(`BILL #${data.bill.bill_no} GENERATED`);
  } else {
    showToast(`BILL #${data.bill.bill_no} SAVED — PRESS [+] TO PRINT`);
  }
}

async function printCurrentOrLastBill() {
  const modal = document.getElementById("receiptModal");
  if (!modal.classList.contains("hidden")) {
    window.print();
    return;
  }
  if (state.cart.length > 0) {
    await saveBill(true);
    return;
  }
  if (state.lastSavedBill) {
    const d = state.lastSavedBill;
    printReceiptDirect(`BILL #${d.bill.bill_no}`, formatReceipt(d.bill, d.items), true);
    return;
  }
  showToast("No bill to print!");
}

async function printKot() {
  if (state.isDayClosed) return showToast(`Daily sales closed! KOT locked until ${state.closedInfo?.unlock_at || "4 hours after closing"}.`);
  if (state.cart.length === 0) return showToast("No items for KOT!");
  const payload = {
    order_type: document.getElementById("orderType").value,
    table_no: document.getElementById("tableSelect").value,
    waiter_name: document.getElementById("waiterSelect").value,
    items: state.cart,
  };
  const data = await api("/api/kots", { method: "POST", body: JSON.stringify(payload) });
  const k = data.kot;
  const lines = [
    "         KITCHEN ORDER TICKET",
    "----------------------------------------",
    `KOT No : ${k.kot_no}     Date: ${k.kot_date}`,
    `Time   : ${k.kot_time}   Type: ${k.order_type}`,
    `Table  : ${k.table_no || "-"}    Waiter: ${k.waiter_name || "-"}`,
    "----------------------------------------",
    "Item                                 Qty",
    "----------------------------------------",
    ...state.cart.map((c) => `${c.name.slice(0, 34).padEnd(35, " ")} ${String(c.qty).padStart(4, " ")}`),
    "----------------------------------------",
  ];
  openReceiptModal(`KOT #${k.kot_no}`, lines.join("\n"));
}

async function loadBills(dateFilter = "") {
  const url = dateFilter ? `/api/bills?date=${encodeURIComponent(dateFilter)}` : "/api/bills";
  const data = await api(url);
  document.getElementById("billsTableBody").innerHTML = data.bills
    .map(
      (b) => `
      <tr>
        <td><strong>#${b.bill_no}</strong></td>
        <td>${b.bill_date}</td>
        <td>${b.bill_time}</td>
        <td>${b.order_type}</td>
        <td>${b.table_no || "-"}</td>
        <td>${b.waiter_name || "-"}</td>
        <td>${b.payment_mode}</td>
        <td class="num">${fmt(b.total_amt)}</td>
        <td class="${b.status === "PAID" ? "badge-ok" : "badge-warn"}">${b.status}</td>
        <td>
          <button class="dos-btn sm" onclick="reprintBill(${b.bill_no})">PRINT</button>
        </td>
      </tr>`
    )
    .join("");
}

window.reprintBill = async (billNo) => {
  const data = await api(`/api/bills/${billNo}`);
  printReceiptDirect(`BILL #${billNo} (COPY)`, formatReceipt(data.bill, data.items), true);
};

function renderItemsTable() {
  const q = document.getElementById("manageItemSearch").value.trim().toLowerCase();
  const filtered = state.items.filter(
    (i) => !q || i.code.toLowerCase().includes(q) || i.name.toLowerCase().includes(q)
  );
  document.getElementById("itemsTableBody").innerHTML = filtered
    .map(
      (i) => `
      <tr>
        <td><strong>${i.code}</strong></td>
        <td>${i.name}</td>
        <td>${i.group_name || "-"}</td>
        <td class="num">${fmt(i.price)}</td>
        <td class="${i.is_blocked ? "badge-warn" : "badge-ok"}">${i.is_blocked ? "BLOCKED" : "ACTIVE"}</td>
        <td>
          ${isAdmin() ? `<button class="dos-btn sm" onclick="editItem(${i.id})">EDIT</button>
          <button class="dos-btn sm" onclick="toggleBlockItem(${i.id})">${i.is_blocked ? "RELEASE" : "BLOCK"}</button>` : `<span>VIEW ONLY</span>`}
        </td>
      </tr>`
    )
    .join("");
}

window.editItem = (id) => {
  const it = state.items.find((x) => x.id === id);
  if (!it) return;
  document.getElementById("itemFormTitle").textContent = `EDIT ITEM #${it.code}`;
  document.getElementById("editItemId").value = it.id;
  document.getElementById("itemCode").value = it.code;
  document.getElementById("itemName").value = it.name;
  document.getElementById("itemGroup").value = it.group_id || "";
  document.getElementById("itemPrice").value = it.price;
};

window.toggleBlockItem = async (id) => {
  await api(`/api/items/${id}/toggle-block`, { method: "PATCH" });
  await bootstrap();
};

async function loadSalesReport() {
  const from = document.getElementById("repFrom").value;
  const to = document.getElementById("repTo").value;
  const categoryId = document.getElementById("repCategory").value || "ALL";
  const data = await api(`/api/reports/sales?from=${from}&to=${to}&category_id=${encodeURIComponent(categoryId)}`);
  let tb = 0, ts = 0, tr = 0, tn = 0;
  document.getElementById("reportDailyBody").innerHTML = data.daily
    .map((d) => {
      tb += d.bills; ts += d.sales; tr += d.refund; tn += d.net_sales;
      return `<tr><td>${d.bill_date}</td><td class="num">${d.bills}</td><td class="num">${fmt(d.sales)}</td><td class="num">${fmt(d.refund)}</td><td class="num">${fmt(d.net_sales)}</td></tr>`;
    })
    .join("");
  document.getElementById("reportDailyFoot").innerHTML =
    `<tr style="color:#ffffff;font-weight:700;border-top:1px solid #ffffff"><td>TOTAL</td><td class="num">${tb}</td><td class="num">${fmt(ts)}</td><td class="num">${fmt(tr)}</td><td class="num">${fmt(tn)}</td></tr>`;

  document.getElementById("reportCategoryBody").innerHTML = (data.by_category || [])
    .map((c) => `<tr><td>${c.category}</td><td class="num">${c.qty}</td><td class="num">${fmt(c.amount)}</td></tr>`)
    .join("");

  document.getElementById("reportPayBody").innerHTML = data.by_payment
    .map((p) => `<tr><td>${p.payment_mode}</td><td class="num">${p.count}</td><td class="num">${fmt(p.total)}</td></tr>`)
    .join("");
  document.getElementById("reportTopItemsBody").innerHTML = data.top_items
    .map((t) => `<tr><td>${t.item_code}</td><td>${t.item_name}</td><td>${t.category || "-"}</td><td class="num">${t.qty}</td><td class="num">${fmt(t.amount)}</td></tr>`)
    .join("");
  window._lastSalesReport = data;
}

function setReportRange(mode) {
  const now = new Date();
  const toStr = now.toISOString().slice(0, 10);
  let fromDate = new Date(now);
  if (mode === "weekly") {
    const day = now.getDay(); // 0=Sun..6=Sat
    const diff = day === 0 ? 6 : day - 1;
    fromDate.setDate(now.getDate() - diff);
  } else if (mode === "monthly") {
    fromDate.setDate(1);
  }
  document.getElementById("repFrom").value = fromDate.toISOString().slice(0, 10);
  document.getElementById("repTo").value = toStr;
  loadSalesReport();
}

function formatZReport(c) {
  const payList = typeof c.payment_json === "string" ? JSON.parse(c.payment_json || "[]") : (c.payment_json || []);
  const catList = typeof c.category_json === "string" ? JSON.parse(c.category_json || "[]") : (c.category_json || []);
  const lines = [
    `             ${state.company.name || "Udupi Gardenia"}`,
    "          DAILY CLOSING (Z-REPORT)",
    `Date      : ${c.close_date}`,
    `Closed At : ${c.closed_at}`,
    "----------------------------------------",
    `Paid Bills   : ${String(c.paid_bills).padStart(24)}`,
    `Refund Bills : ${String(c.refund_bills).padStart(24)}`,
    `Gross Sales  : ${fmt(c.gross_sales).padStart(24)}`,
    `Refunds      : ${fmt(c.refund_amt).padStart(24)}`,
    "========================================",
    `NET SALES    : ${fmt(c.net_sales).padStart(24)}`,
    "========================================",
    "PAYMENT BREAKDOWN:",
    ...payList.map((p) => `${p.payment_mode.padEnd(20)} ${String(p.count).padStart(4)} ${fmt(p.total).padStart(14)}`),
    "----------------------------------------",
    "CATEGORY BREAKDOWN:",
    ...catList.map((g) => `${g.category.slice(0, 20).padEnd(20)} ${String(g.qty).padStart(4)} ${fmt(g.amount).padStart(14)}`),
    "----------------------------------------",
    c.notes ? `Notes: ${c.notes}` : null,
  ].filter(Boolean);
  return lines.join("\n");
}

async function loadDailyClose() {
  const targetDate = document.getElementById("closeDateInput").value || new Date().toISOString().slice(0, 10);
  const data = await api(`/api/daily-close?date=${encodeURIComponent(targetDate)}`);
  const s = data.summary;
  const banner = document.getElementById("closeStatusBanner");
  const closeBtn = document.getElementById("confirmCloseDayBtn");
  const notesEl = document.getElementById("closeNotesInput");
  if (data.closure) {
    banner.innerHTML = `<span class="badge-ok">CLOSED (LOCKED)</span> on ${data.closure.closed_at} — Billing locked for ${data.date}`;
    notesEl.value = data.closure.notes || "";
    notesEl.disabled = true;
    closeBtn.disabled = true;
    closeBtn.textContent = "DAY ALREADY CLOSED";
  } else {
    banner.innerHTML = `<span class="badge-warn">OPEN</span> — Not closed yet for ${data.date}`;
    notesEl.value = "";
    notesEl.disabled = false;
    closeBtn.disabled = false;
    closeBtn.textContent = "CLOSE DAILY SALES & PRINT Z-REPORT";
  }

  document.getElementById("closeSummaryBody").innerHTML = `
    <tr><td>Paid Bills</td><td class="num"><strong>${s.paid_bills}</strong></td></tr>
    <tr><td>Refund Bills</td><td class="num">${s.refund_bills}</td></tr>
    <tr><td>Gross Sales</td><td class="num">${fmt(s.gross_sales)}</td></tr>
    <tr><td>Refund Amount</td><td class="num">${fmt(s.refund_amt)}</td></tr>
    <tr><td style="color:#22c55e;font-weight:700">NET SALES</td><td class="num" style="color:#22c55e;font-weight:700">${fmt(s.net_sales)}</td></tr>
  `;

  document.getElementById("closeCategoryBody").innerHTML = (data.by_category || [])
    .map((c) => `<tr><td>${c.category}</td><td class="num">${c.qty}</td><td class="num">${fmt(c.amount)}</td></tr>`)
    .join("") || `<tr><td colspan="3" style="color:#64748b">No sales for this date</td></tr>`;

  window._closeHistoryMap = {};
  document.getElementById("closeHistoryBody").innerHTML = (data.history || [])
    .map((h) => {
      window._closeHistoryMap[h.close_date] = h;
      return `<tr>
        <td><strong>${h.close_date}</strong></td>
        <td class="num">${h.paid_bills}</td>
        <td class="num">${fmt(h.net_sales)}</td>
        <td>${h.closed_at}</td>
        <td><button class="dos-btn sm" onclick="printClosure('${h.close_date}')">PRINT</button></td>
      </tr>`;
    })
    .join("");
}

window.printClosure = (closeDate) => {
  const c = window._closeHistoryMap && window._closeHistoryMap[closeDate];
  if (c) printReceiptDirect(`Z-REPORT ${closeDate}`, formatZReport(c));
};

async function confirmCloseDay() {
  const targetDate = document.getElementById("closeDateInput").value || new Date().toISOString().slice(0, 10);
  if (!confirm(`1st Confirmation: Close daily sales for ${targetDate}?`)) return;
  if (!confirm(`2nd Confirmation (FINAL): After closing, NO new bills or KOTs can be made until 5:00 AM next business day. Proceed?`)) return;

  const notes = document.getElementById("closeNotesInput").value.trim();
  const data = await api("/api/daily-close", {
    method: "POST",
    body: JSON.stringify({ date: targetDate, notes }),
  });
  await bootstrap();
  await loadDailyClose();
  printReceiptDirect(`Z-REPORT ${targetDate}`, formatZReport(data.closure));
  showToast(`DAILY SALES CLOSED — LOCKED UNTIL ${data.closure.unlock_at}`);
}

function applyPrintSettings() {
  const c = state.company || {};
  const root = document.documentElement.style;
  root.setProperty("--print-width", c.print_paper_width === "58mm" ? "48mm" : "72mm");
  root.setProperty("--print-font-size", `${Number(c.print_font_size || 11)}px`);
  root.setProperty("--print-font-weight", c.print_bold ? "700" : "400");
  root.setProperty("--print-feed-bottom", `${Math.max(0, Number(c.print_feed_lines ?? 0)) * 2}mm`);
}

function populateCompanyForm() {
  document.getElementById("compName").value = state.company.name || "";
  document.getElementById("compTagline").value = state.company.tagline || "";
  document.getElementById("compAddress").value = state.company.address || "";
  document.getElementById("compPhone").value = state.company.phone || "";
  document.getElementById("compGstin").value = state.company.gstin || "";
  document.getElementById("compFooter").value = state.company.receipt_footer || "";
  document.getElementById("compPaperWidth").value = state.company.print_paper_width || "80mm";
  document.getElementById("compFontSize").value = state.company.print_font_size ?? 11;
  document.getElementById("compFeedLines").value = state.company.print_feed_lines ?? 3;
  document.getElementById("compPrintBold").value = state.company.print_bold ? "1" : "0";
  state.pendingQr = state.company.payment_qr || "";
  applyPrintSettings();
  updateQrPreview();
  loadPrintersDropdown();
}

async function loadPrintersDropdown() {
  const sel = document.getElementById("compPrinter");
  if (!sel) return;
  const saved = (state.company && state.company.thermal_printer) || "";
  try {
    const data = await api("/api/printers");
    const printers = data.printers || [];
    const autoName = data.auto_printer ? ` (${data.auto_printer})` : " (none detected)";
    const opts = [
      `<option value="">Auto: Connected Thermal Printer${escHtml(autoName)}</option>`,
      `<option value="__BROWSER__">Browser Print Dialog</option>`,
    ].concat(
      printers.map((p) => `<option value="${escHtml(p)}">${escHtml(p)}</option>`)
    );
    if (saved && saved !== "__BROWSER__" && !printers.includes(saved)) {
      opts.push(`<option value="${escHtml(saved)}">${escHtml(saved)} (offline)</option>`);
    }
    sel.innerHTML = opts.join("");
    sel.value = saved;
  } catch (_) {
    sel.value = saved;
  }
}

function updateQrPreview() {
  const wrap = document.getElementById("compQrPreviewWrap");
  const img = document.getElementById("compQrPreview");
  if (state.pendingQr) {
    img.src = state.pendingQr;
    wrap.classList.remove("hidden");
  } else {
    img.src = "";
    wrap.classList.add("hidden");
  }
}

function renderSetupLists() {
  document.getElementById("waitersList").innerHTML = state.waiters
    .map((w) => `<span>${w.code}:${w.name}</span>`)
    .join("");
  document.getElementById("tablesList").innerHTML = state.tables
    .map((t) => `<span>${t.table_no}</span>`)
    .join("");
  const usersEl = document.getElementById("usersList");
  if (usersEl) {
    usersEl.innerHTML = (state.users || [])
      .map((u) => {
        const badge = u.active ? "ACTIVE" : "DISABLED";
        const toggleBtn =
          state.session && u.username !== state.session.username
            ? ` <button type="button" class="dos-btn sm" onclick="toggleUserActive(${u.id})">${u.active ? "DISABLE" : "ENABLE"}</button>`
            : "";
        return `<span>${u.username} (${u.role}) [${badge}]${toggleBtn}</span>`;
      })
      .join("");
  }
  renderBackupsList();
}

function renderBackupsList() {
  const el = document.getElementById("backupsList");
  if (!el) return;
  if (!state.backups || state.backups.length === 0) {
    el.innerHTML = `<span>No backups listed yet</span>`;
    return;
  }
  el.innerHTML = state.backups
    .slice(0, 8)
    .map((b) => `<span>${b.filename} (${Math.round(b.size_bytes / 1024)} KB)</span>`)
    .join("");
}

async function loadBackups() {
  if (!isAdmin()) return;
  const data = await api("/api/backups");
  state.backups = data.backups || [];
  renderBackupsList();
}

window.toggleUserActive = async (id) => {
  await api(`/api/users/${id}/toggle-active`, { method: "PATCH" });
  await bootstrap();
  showToast("USER STATUS UPDATED");
};

function switchView(viewName) {
  if (["reports", "setup", "close"].includes(viewName) && !isAdmin()) {
    return showToast("Admin role required!");
  }
  document.querySelectorAll(".fkey[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === viewName));
  document.querySelectorAll(".dos-view").forEach((v) => v.classList.toggle("active", v.id === `view-${viewName}`));
  if (viewName === "pos") document.getElementById("entryCode").focus();
  if (viewName === "bills") loadBills(document.getElementById("billsFilterDate").value);
  if (viewName === "reports") loadSalesReport();
  if (viewName === "setup") loadBackups();
  if (viewName === "close") loadDailyClose();
}

function wireEvents() {
  document.querySelectorAll(".fkey[data-view]").forEach((btn) => {
    btn.onclick = () => switchView(btn.dataset.view);
  });

  const entryCode = document.getElementById("entryCode");
  const entryName = document.getElementById("entryNamePreview");
  const entryQty = document.getElementById("entryQty");
  const entryRate = document.getElementById("entryRatePreview");
  const suggestBox = document.getElementById("codeSuggest");

  entryCode.addEventListener("input", () => {
    const val = entryCode.value.trim().toLowerCase();
    const exact = state.items.find((i) => i.code.toLowerCase() === val);
    if (exact) {
      entryName.value = exact.is_blocked ? `${exact.name} [BLOCKED]` : exact.name;
      entryRate.value = fmt(exact.price);
    } else {
      entryName.value = "";
      entryRate.value = "0.00";
    }
  });

  entryCode.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      commitEntry();
    }
  });

  entryQty.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      entryName.focus();
      entryName.select();
    }
  });

  entryName.addEventListener("keydown", (e) => {
    const items = suggestBox.querySelectorAll(".suggest-item");
    if (e.key === "ArrowDown" && !suggestBox.classList.contains("hidden") && items.length > 0) {
      e.preventDefault();
      state.selectedSuggestIdx = Math.min(state.selectedSuggestIdx + 1, items.length - 1);
      items.forEach((el, idx) => el.classList.toggle("active", idx === state.selectedSuggestIdx));
      return;
    }
    if (e.key === "ArrowUp" && !suggestBox.classList.contains("hidden") && items.length > 0) {
      e.preventDefault();
      state.selectedSuggestIdx = Math.max(state.selectedSuggestIdx - 1, 0);
      items.forEach((el, idx) => el.classList.toggle("active", idx === state.selectedSuggestIdx));
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if (!suggestBox.classList.contains("hidden") && items.length > 0) {
        const pickIdx = state.selectedSuggestIdx >= 0 ? state.selectedSuggestIdx : 0;
        const pickedCode = items[pickIdx].dataset.code;
        const it = state.items.find((x) => x.code === pickedCode);
        if (it) {
          entryCode.value = it.code;
          entryName.value = it.name;
          entryRate.value = fmt(it.price);
        }
        suggestBox.classList.add("hidden");
        state.selectedSuggestIdx = -1;
      }
      entryCode.focus();
      entryCode.select();
    }
  });

  entryName.addEventListener("input", () => {
    state.selectedSuggestIdx = -1;
    const q = entryName.value.trim().toLowerCase();
    if (!q) {
      suggestBox.classList.add("hidden");
      return;
    }
    const matches = state.items.filter(
      (i) => !i.is_blocked && (i.name.toLowerCase().includes(q) || i.code.toLowerCase().includes(q))
    ).slice(0, 12);
    if (matches.length === 0) {
      suggestBox.classList.add("hidden");
      return;
    }
    suggestBox.innerHTML = matches
      .map((m) => `<div class="suggest-item" data-code="${m.code}"><span>${m.code} - ${m.name}</span><span>${fmt(m.price)}</span></div>`)
      .join("");
    suggestBox.classList.remove("hidden");
    suggestBox.querySelectorAll(".suggest-item").forEach((el) => {
      el.onclick = () => {
        const it = state.items.find((x) => x.code === el.dataset.code);
        if (it) {
          entryCode.value = it.code;
          entryName.value = it.name;
          entryRate.value = fmt(it.price);
          suggestBox.classList.add("hidden");
          state.selectedSuggestIdx = -1;
          entryCode.focus();
          entryCode.select();
        }
      };
    });
  });

  document.getElementById("addLineBtn").onclick = commitEntry;
  const refFilterEl = document.getElementById("refFilter");
  refFilterEl.addEventListener("input", renderRefCodeList);
  document.getElementById("refCategory").addEventListener("change", renderRefCodeList);
  refFilterEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      if (state.isDayClosed) return showToast(`Daily sales closed! Billing locked until ${state.closedInfo?.unlock_at || "4 hours after closing"}.`);
      const q = refFilterEl.value.trim().toLowerCase();
      if (!q) return;
      const exact = state.items.find((i) => i.code.toLowerCase() === q && !i.is_blocked);
      const matches = state.items.filter(
        (i) => !i.is_blocked && (i.code.toLowerCase().includes(q) || i.name.toLowerCase().includes(q))
      );
      const picked = exact || (matches.length === 1 ? matches[0] : null);
      if (picked) {
        const qty = Number(document.getElementById("entryQty").value || 1);
        addItemToCart(picked, qty);
        refFilterEl.value = "";
        renderRefCodeList();
        document.getElementById("entryQty").value = "1";
      } else {
        showToast("No unique active item for: " + q);
      }
    }
  });
  document.getElementById("discountPct").addEventListener("input", renderCart);
  document.getElementById("clearCartBtn").onclick = () => {
    state.cart = [];
    renderCart();
    clearEntryInputs();
  };
  document.getElementById("saveBillBtn").onclick = () => saveBill(false);
  document.getElementById("printBillBtn").onclick = printCurrentOrLastBill;
  document.getElementById("kotBtn").onclick = printKot;
  document.getElementById("closeModalBtn").onclick = () => {
    document.getElementById("receiptModal").classList.add("hidden");
    document.getElementById("entryCode").focus();
  };
  document.getElementById("printModalBtn").onclick = () => window.print();

  document.getElementById("billsFilterDate").addEventListener("change", (e) => loadBills(e.target.value));
  document.getElementById("billsShowAllBtn").onclick = () => {
    document.getElementById("billsFilterDate").value = "";
    loadBills("");
  };
  document.getElementById("manageItemSearch").addEventListener("input", renderItemsTable);
  document.getElementById("resetItemFormBtn").onclick = () => {
    document.getElementById("itemForm").reset();
    document.getElementById("editItemId").value = "";
    document.getElementById("itemFormTitle").textContent = "ADD / EDIT ITEM";
  };
  document.getElementById("itemForm").onsubmit = async (e) => {
    e.preventDefault();
    const id = document.getElementById("editItemId").value;
    const payload = {
      code: document.getElementById("itemCode").value,
      name: document.getElementById("itemName").value,
      group_id: Number(document.getElementById("itemGroup").value) || null,
      price: Number(document.getElementById("itemPrice").value),
      tax_rate: 0,
    };
    if (id) await api(`/api/items/${id}`, { method: "PUT", body: JSON.stringify(payload) });
    else await api("/api/items", { method: "POST", body: JSON.stringify(payload) });
    document.getElementById("resetItemFormBtn").click();
    await bootstrap();
    showToast("ITEM SAVED");
  };
  document.getElementById("importItemsBtn").onclick = async () => {
    const fileInput = document.getElementById("importItemsFile");
    const file = fileInput.files && fileInput.files[0];
    if (!file) return showToast("Select a .txt file first!");
    const text = await file.text();
    const defaultGroupId = Number(document.getElementById("itemGroup").value) || null;
    const res = await api("/api/items/import", {
      method: "POST",
      body: JSON.stringify({ text, default_group_id: defaultGroupId }),
    });
    fileInput.value = "";
    await bootstrap();
    const errNote = res.errors && res.errors.length ? ` (${res.errors.length} skipped)` : "";
    showToast(`Imported: ${res.inserted} added, ${res.updated} updated${errNote}`);
  };

  document.getElementById("repDailyBtn").onclick = () => setReportRange("daily");
  document.getElementById("repWeeklyBtn").onclick = () => setReportRange("weekly");
  document.getElementById("repMonthlyBtn").onclick = () => setReportRange("monthly");
  document.getElementById("repCategory").addEventListener("change", loadSalesReport);
  document.getElementById("loadReportBtn").onclick = loadSalesReport;
  document.getElementById("printReportBtn").onclick = () => {
    const d = window._lastSalesReport;
    if (!d) return;
    const lines = [
      `             ${state.company.name || "Udupi Gardenia"}`,
      "             Sales Statement",
      `From: ${d.from}  To: ${d.to}`,
      "----------------------------------------",
      "Date       Bills    Sales Refund NetSales",
      "----------------------------------------",
      ...d.daily.map(
        (r) =>
          `${r.bill_date} ${String(r.bills).padStart(5)} ${r.sales.toFixed(0).padStart(8)} ${r.refund.toFixed(0).padStart(6)} ${r.net_sales.toFixed(0).padStart(8)}`
      ),
      "----------------------------------------",
      "CATEGORY-WISE SALES:",
      ...(d.by_category || []).map(
        (c) => `${c.category.slice(0, 20).padEnd(20)} ${String(c.qty).padStart(4)} ${fmt(c.amount).padStart(14)}`
      ),
      "----------------------------------------",
    ];
    printReceiptDirect("SALES STATEMENT", lines.join("\n"));
  };

  document.getElementById("refreshCloseBtn").onclick = loadDailyClose;
  document.getElementById("closeDateInput").addEventListener("change", loadDailyClose);
  document.getElementById("confirmCloseDayBtn").onclick = confirmCloseDay;

  document.getElementById("showQrBtn").onclick = () => {
    if (!state.company.payment_qr) {
      return showToast("Upload payment scanner in F5 SETUP first!");
    }
    const total = document.getElementById("cartTotal").textContent;
    openReceiptModal(`PAYMENT SCANNER — RS. ${total}`, "", true);
  };

  document.getElementById("compQrFile").addEventListener("change", (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      state.pendingQr = reader.result;
      updateQrPreview();
    };
    reader.readAsDataURL(file);
  });

  document.getElementById("removeQrBtn").onclick = () => {
    state.pendingQr = "";
    document.getElementById("compQrFile").value = "";
    updateQrPreview();
  };

  document.getElementById("refreshPrintersBtn").onclick = loadPrintersDropdown;
  document.getElementById("testPrinterBtn").onclick = async () => {
    const printer = document.getElementById("compPrinter").value;
    if (printer === "__BROWSER__") return showToast("Browser Print mode selected — pick Auto or a thermal printer to test raw print!");
    await api("/api/print/raw", {
      method: "POST",
      body: JSON.stringify({
        printer_name: printer,
        text: `${state.company.name || "Udupi Gardenia"}\n----------------------------------------\nTEST PRINT OK\nAuto-cut check\n----------------------------------------`,
      }),
    });
    showToast("Test receipt sent to thermal printer");
  };

  document.getElementById("companyForm").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/company", {
      method: "PUT",
      body: JSON.stringify({
        name: document.getElementById("compName").value,
        tagline: document.getElementById("compTagline").value,
        address: document.getElementById("compAddress").value,
        phone: document.getElementById("compPhone").value,
        gstin: document.getElementById("compGstin").value,
        receipt_footer: document.getElementById("compFooter").value,
        thermal_printer: document.getElementById("compPrinter").value,
        print_paper_width: document.getElementById("compPaperWidth").value,
        print_font_size: Number(document.getElementById("compFontSize").value || 11),
        print_feed_lines: Number(document.getElementById("compFeedLines").value || 0),
        print_bold: Number(document.getElementById("compPrintBold").value || 0),
        payment_qr: state.pendingQr || "",
      }),
    });
    await bootstrap();
    showToast("PROFILE SAVED");
  };

  document.getElementById("waiterForm").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/waiters", {
      method: "POST",
      body: JSON.stringify({
        code: document.getElementById("newWaiterCode").value,
        name: document.getElementById("newWaiterName").value,
      }),
    });
    e.target.reset();
    await bootstrap();
  };

  document.getElementById("tableForm").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/tables", {
      method: "POST",
      body: JSON.stringify({
        table_no: document.getElementById("newTableNo").value,
        section: document.getElementById("newTableSection").value,
      }),
    });
    e.target.reset();
    await bootstrap();
  };

  document.getElementById("userForm").onsubmit = async (e) => {
    e.preventDefault();
    try {
      await api("/api/users", {
        method: "POST",
        body: JSON.stringify({
          username: document.getElementById("newUsername").value,
          password: document.getElementById("newPassword").value,
          role: document.getElementById("newUserRole").value,
        }),
      });
      e.target.reset();
      await bootstrap();
      showToast("USER ADDED");
    } catch (err) {
      showToast(err.message);
    }
  };

  document.getElementById("createBackupBtn").onclick = async () => {
    try {
      const data = await api("/api/backups", { method: "POST", body: JSON.stringify({}) });
      state.backups = data.backups || [];
      renderBackupsList();
      showToast(`BACKUP SAVED: ${data.backup || "OK"}`);
    } catch (err) {
      showToast(err.message);
    }
  };

  document.getElementById("openChangePwdBtn").onclick = () => {
    document.getElementById("changePwdModalForm").reset();
    document.getElementById("changePwdModal").classList.remove("hidden");
    document.getElementById("modalCurrentPwd").focus();
  };

  document.getElementById("closePwdModalBtn").onclick = () => {
    document.getElementById("changePwdModal").classList.add("hidden");
    document.getElementById("entryCode").focus();
  };

  document.getElementById("changePwdModalForm").onsubmit = async (e) => {
    e.preventDefault();
    const curPwd = document.getElementById("modalCurrentPwd").value;
    const newPwd = document.getElementById("modalNewPwd").value;
    const confPwd = document.getElementById("modalConfirmPwd").value;
    if (newPwd !== confPwd) {
      return showToast("Passwords do not match!");
    }
    try {
      await api("/api/change-password", {
        method: "POST",
        body: JSON.stringify({ current_password: curPwd, new_password: newPwd }),
      });
      document.getElementById("changePwdModal").classList.add("hidden");
      showToast("PASSWORD UPDATED");
    } catch (err) {
      showToast(err.message);
    }
  };

  document.getElementById("logoutAllBtn").onclick = async () => {
    await api("/api/logout-all", { method: "POST", body: JSON.stringify({}) });
    state.token = "";
    state.csrfToken = "";
    sessionStorage.removeItem("udupi_token");
    sessionStorage.removeItem("udupi_csrf_token");
    window.location.replace("/login.html");
  };

  document.getElementById("logoutBtn").onclick = async () => {
    await api("/api/logout", { method: "POST", body: JSON.stringify({}) });
    state.token = "";
    state.csrfToken = "";
    sessionStorage.removeItem("udupi_token");
    sessionStorage.removeItem("udupi_csrf_token");
    window.location.replace("/login.html");
  };

  document.addEventListener("keydown", (e) => {
    if (e.key === "F1") { e.preventDefault(); switchView("pos"); }
    if (e.key === "F2") { e.preventDefault(); switchView("bills"); }
    if (e.key === "F3") { e.preventDefault(); switchView("items"); }
    if (e.key === "F4") { e.preventDefault(); switchView("reports"); }
    if (e.key === "F5") { e.preventDefault(); switchView("setup"); }
    if (e.key === "F6") { e.preventDefault(); switchView("close"); }
    if (e.key === "F8") { e.preventDefault(); printKot(); }
    if (e.key === "F9") { e.preventDefault(); saveBill(false); }
    if (e.key === "+" || e.code === "NumpadAdd") {
      e.preventDefault();
      printCurrentOrLastBill();
    }
    if (e.key === "Escape") {
      const pwdModal = document.getElementById("changePwdModal");
      if (pwdModal && !pwdModal.classList.contains("hidden")) {
        pwdModal.classList.add("hidden");
        document.getElementById("entryCode").focus();
        return;
      }
      const modal = document.getElementById("receiptModal");
      if (!modal.classList.contains("hidden")) {
        modal.classList.add("hidden");
        document.getElementById("entryCode").focus();
      } else {
        clearEntryInputs();
      }
    }
  });
}

(async function init() {
  const today = new Date().toISOString().slice(0, 10);
  document.getElementById("billsFilterDate").value = today;
  document.getElementById("repFrom").value = today.slice(0, 8) + "01";
  document.getElementById("repTo").value = today;
  document.getElementById("closeDateInput").value = today;
  updateClock();
  wireEvents();
  await bootstrap();
  renderCart();
  const qtyEl = document.getElementById("entryQty");
  qtyEl.focus();
  qtyEl.select();
})();
