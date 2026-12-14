(() => {
  "use strict";

  const state = {
    symbols: ["AAPL", "MSFT", "GOOGL", "NVDA", "TSLA"],
    activeSymbol: "AAPL",
    authMode: "login",
    user: null,
    ws: null,
    reconnectTimer: null,
    editingOrder: null,
  };

  // Shared polite live region for announcing form validation errors after interaction
  const announcer = document.createElement("div");
  announcer.setAttribute("aria-live", "polite");
  announcer.className = "visually-hidden";
  document.body.append(announcer);

  let announceTimer = null;
  let announcedField = null;
  const flagged = new WeakSet();
  const announced = new WeakSet();
  const dirtyState = new WeakMap();
  const supportsUserInvalid = CSS.supports("selector(:user-invalid)");

  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
  };

  const spokenText = (node) => {
    const copy = node.cloneNode(true);
    copy.querySelectorAll('[aria-hidden="true"]').forEach((n) => n.remove());
    copy
      .querySelectorAll('[role="img"][aria-label]')
      .forEach((n) => n.replaceWith(`${n.getAttribute("aria-label")}: `));
    return copy.textContent.replace(/\s+/g, " ").trim();
  };

  const announceError = (el) => {
    const errorEl = document.getElementById(el.dataset.error);
    if (!errorEl) return;
    const label = el.labels?.[0] ? `${spokenText(el.labels[0])}: ` : "";
    clearTimeout(announceTimer);
    announcer.textContent = "";
    announcedField = el;
    announceTimer = setTimeout(() => {
      announcer.textContent = label + spokenText(errorEl);
    }, 450);
  };

  const isFieldInvalidAfterInteraction = (el) => {
    if (supportsUserInvalid) return el.matches(":user-invalid");
    const s = dirtyState.get(el);
    return Boolean(s && s.hasBlurred && !el.validity.valid);
  };

  const syncFieldAria = (el, announce = false) => {
    if (!el.matches?.("input, select, textarea")) return;
    const invalid = isFieldInvalidAfterInteraction(el);
    if (!supportsUserInvalid) {
      const s = dirtyState.get(el);
      if (s?.hasBlurred) {
        el.classList.toggle("user-invalid-fallback", !el.validity.valid);
        el.classList.toggle("user-valid-fallback", el.validity.valid);
      }
    }
    if (invalid) {
      if (announce && !announced.has(el)) {
        announceError(el);
        announced.add(el);
      }
      el.setAttribute("aria-invalid", "true");
      linkError(el, true);
      flagged.add(el);
    } else if (flagged.has(el) || el.getAttribute("aria-invalid") !== "true") {
      el.setAttribute("aria-invalid", "false");
      linkError(el, false);
      flagged.delete(el);
      announced.delete(el);
      if (announcedField === el) {
        clearTimeout(announceTimer);
        announcer.textContent = "";
      }
    }
  };

  document.querySelectorAll("input, select, textarea").forEach((el) => syncFieldAria(el));
  document.addEventListener(
    "blur",
    (e) => {
      const el = e.target;
      if (!supportsUserInvalid && el.matches?.("input, select, textarea")) {
        const s = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
        s.hasBlurred = true;
        dirtyState.set(el, s);
      }
      syncFieldAria(el, true);
    },
    true
  );
  document.addEventListener("input", (e) => {
    const el = e.target;
    if (!supportsUserInvalid && el.matches?.("input, select, textarea")) {
      const s = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
      s.hasInteracted = true;
      dirtyState.set(el, s);
    }
    if (el.hasAttribute("aria-invalid")) syncFieldAria(el);
  });
  document.addEventListener(
    "invalid",
    (e) => {
      const el = e.target;
      if (!supportsUserInvalid) {
        dirtyState.set(el, { hasInteracted: true, hasBlurred: true });
      }
      announced.add(el);
      syncFieldAria(el);
    },
    true
  );
  document.addEventListener(
    "reset",
    (e) => {
      const elements = [...(e.target.elements || [])];
      setTimeout(() => {
        elements.forEach((el) => {
          dirtyState.delete(el);
          el.classList.remove("user-invalid-fallback", "user-valid-fallback");
          syncFieldAria(el);
        });
      });
    },
    true
  );

  // DOM References
  const symbolTabsEl = document.getElementById("symbol-tabs");
  const wsStatusEl = document.getElementById("ws-status");
  const userBadgeEl = document.getElementById("user-badge");
  const userNameLabel = document.getElementById("user-name-label");
  const logoutBtn = document.getElementById("logout-btn");

  const metricSymbol = document.getElementById("metric-symbol");
  const metricLast = document.getElementById("metric-last");
  const metricBid = document.getElementById("metric-bid");
  const metricAsk = document.getElementById("metric-ask");
  const metricSpread = document.getElementById("metric-spread");
  const bookSpreadInline = document.getElementById("book-spread-inline");
  const exportBookLink = document.getElementById("export-book-link");
  const exportTradesLink = document.getElementById("export-trades-link");

  const authCard = document.getElementById("auth-card");
  const authForm = document.getElementById("auth-form");
  const authHeading = document.getElementById("auth-heading");
  const modeLoginBtn = document.getElementById("mode-login-btn");
  const modeRegisterBtn = document.getElementById("mode-register-btn");
  const modeResetBtn = document.getElementById("mode-reset-btn");
  const authEmailField = document.getElementById("auth-email-field");
  const authEmailInput = document.getElementById("auth-email");
  const authTokenField = document.getElementById("auth-token-field");
  const authResetTokenInput = document.getElementById("auth-reset-token");
  const issueResetTokenBtn = document.getElementById("issue-reset-token-btn");
  const authPasswordLabel = document.getElementById("auth-password-label");
  const authPasswordInput = document.getElementById("auth-password");
  const togglePasswordBtn = document.getElementById("toggle-auth-password");
  const authSubmitBtn = document.getElementById("auth-submit-btn");
  const authFeedback = document.getElementById("auth-feedback");

  const orderCard = document.getElementById("order-card");
  const orderForm = document.getElementById("order-form");
  const ticketSymbolPill = document.getElementById("ticket-symbol-pill");
  const priceField = document.getElementById("price-field");
  const stopPriceField = document.getElementById("stop-price-field");
  const disclosedField = document.getElementById("disclosed-field");
  const orderPriceInput = document.getElementById("order-price");
  const orderStopPriceInput = document.getElementById("order-stop-price");
  const orderQtyInput = document.getElementById("order-qty");
  const orderDisclosedInput = document.getElementById("order-disclosed");
  const orderSubmitBtn = document.getElementById("order-submit-btn");
  const orderFeedback = document.getElementById("order-feedback");

  const portfolioCard = document.getElementById("portfolio-card");
  const cashAvailableEl = document.getElementById("cash-available");
  const cashReservedEl = document.getElementById("cash-reserved");
  const cashTotalEl = document.getElementById("cash-total");
  const positionsTbody = document.getElementById("positions-tbody");

  const asksTbody = document.getElementById("asks-tbody");
  const bidsTbody = document.getElementById("bids-tbody");
  const tradeSparklineHost = document.getElementById("trade-sparkline-host");
  const tradesTbody = document.getElementById("trades-tbody");
  const myOrdersCard = document.getElementById("my-orders-card");
  const myOrdersTbody = document.getElementById("my-orders-tbody");

  const adminCard = document.getElementById("admin-card");
  const bulkCreateForm = document.getElementById("bulk-create-form");
  const bulkDeleteForm = document.getElementById("bulk-delete-form");
  const adminFeedback = document.getElementById("admin-feedback");
  const adminUsersTbody = document.getElementById("admin-users-tbody");

  const modifyDialog = document.getElementById("modify-dialog");
  const modifyForm = document.getElementById("modify-form");
  const modifyOrderMeta = document.getElementById("modify-order-meta");
  const modifyPriceInput = document.getElementById("modify-price");
  const modifyQtyInput = document.getElementById("modify-qty");
  const modifyFeedback = document.getElementById("modify-feedback");
  const modifyCloseBtn = document.getElementById("modify-close-btn");
  const modifyCancelBtn = document.getElementById("modify-cancel-btn");
  const modifySaveBtn = document.getElementById("modify-save-btn");

  const fmtUsd = (val) => (val == null ? "—" : `$${Number(val).toFixed(2)}`);

  const setFeedback = (el, message, type) => {
    el.textContent = message;
    el.className = "form-feedback" + (type ? ` is-${type}` : "");
  };

  async function apiFetch(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      credentials: "same-origin",
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  function renderSymbolTabs() {
    symbolTabsEl.replaceChildren();
    state.symbols.forEach((sym) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.role = "tab";
      btn.className = "symbol-tab" + (sym === state.activeSymbol ? " is-active" : "");
      btn.setAttribute("aria-selected", sym === state.activeSymbol ? "true" : "false");
      btn.textContent = sym;
      btn.addEventListener("click", () => selectSymbol(sym));
      symbolTabsEl.append(btn);
    });
  }

  function selectSymbol(symbol) {
    if (!state.symbols.includes(symbol)) return;
    state.activeSymbol = symbol;
    metricSymbol.textContent = symbol;
    ticketSymbolPill.textContent = symbol;
    exportBookLink.href = `/api/export/orderbook/${symbol}.csv`;
    exportTradesLink.href = `/api/export/trades/${symbol}.csv`;
    renderSymbolTabs();
    connectWebSocket(symbol);
    if (state.user) {
      refreshMyOrders();
    }
  }

  function renderOrderBook(book) {
    metricLast.textContent = fmtUsd(book.last_price);
    metricBid.textContent = fmtUsd(book.best_bid);
    metricAsk.textContent = fmtUsd(book.best_ask);
    const spreadText = book.spread != null ? fmtUsd(book.spread) : "—";
    metricSpread.textContent = spreadText;
    bookSpreadInline.textContent = spreadText;

    // Display asks descending so best ask sits closest to the spread banner
    const asks = [...(book.asks || [])].reverse();
    renderBookSide(asksTbody, asks, "ask");
    renderBookSide(bidsTbody, book.bids || [], "bid");
  }

  function renderBookSide(tbody, levels, sideClass) {
    tbody.replaceChildren();
    if (!levels.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 3;
      td.className = "empty-cell";
      td.textContent = sideClass === "ask" ? "No resting asks" : "No resting bids";
      tr.append(td);
      tbody.append(tr);
      return;
    }

    const maxQty = Math.max(1, ...levels.map((l) => Number(l.quantity || 0)));
    levels.forEach((lvl) => {
      const tr = document.createElement("tr");
      const pct = Math.min(100, Math.round((Number(lvl.quantity || 0) / maxQty) * 100));
      tr.className = `book-row ${sideClass === "ask" ? "book-row-ask" : "book-row-bid"}`;
      tr.style.setProperty("--depth-pct", `${pct}%`);
      tr.title = "Click to fill limit price";
      tr.addEventListener("click", () => {
        const limitRadio = document.getElementById("type-limit");
        limitRadio.checked = true;
        syncOrderTicketMode();
        orderPriceInput.value = Number(lvl.price).toFixed(2);
        syncFieldAria(orderPriceInput);
      });

      const tdPrice = document.createElement("td");
      tdPrice.className = sideClass === "ask" ? "ask-text" : "bid-text";
      tdPrice.textContent = fmtUsd(lvl.price);

      const tdQty = document.createElement("td");
      tdQty.className = "num";
      tdQty.textContent = String(lvl.quantity);

      const tdCount = document.createElement("td");
      tdCount.className = "num";
      tdCount.textContent = String(lvl.order_count);

      tr.append(tdPrice, tdQty, tdCount);
      tbody.append(tr);
    });
  }

  function renderTradeSparkline(trades) {
    tradeSparklineHost.replaceChildren();
    if (!trades || trades.length < 2) return;
    const ordered = [...trades].reverse();
    const prices = ordered.map((t) => Number(t.price));
    const minP = Math.min(...prices);
    const maxP = Math.max(...prices);
    const span = Math.max(0.01, maxP - minP);
    const w = 320;
    const h = 72;
    const pad = 8;
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Recent trade prices from ${minP.toFixed(2)} to ${maxP.toFixed(2)}`);

    const d = prices
      .map((p, i) => {
        const x = pad + (i / (prices.length - 1)) * (w - pad * 2);
        const y = h - pad - ((p - minP) / span) * (h - pad * 2);
        return `${i === 0 ? "M" : "L"} ${x.toFixed(1)} ${y.toFixed(1)}`;
      })
      .join(" ");

    const path = document.createElementNS(svgNS, "path");
    path.setAttribute("d", d);
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "2");
    svg.append(path);
    tradeSparklineHost.append(svg);
  }

  function renderTrades(trades) {
    renderTradeSparkline(trades);
    tradesTbody.replaceChildren();
    if (!trades.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 3;
      td.className = "empty-cell";
      td.textContent = "No trades executed yet";
      tr.append(td);
      tradesTbody.append(tr);
      return;
    }

    trades.forEach((t) => {
      const tr = document.createElement("tr");
      const tdTime = document.createElement("td");
      const dt = new Date(t.executed_at);
      tdTime.textContent = Number.isNaN(dt.getTime()) ? t.executed_at : dt.toLocaleTimeString();

      const tdPrice = document.createElement("td");
      tdPrice.className = "num";
      tdPrice.textContent = fmtUsd(t.price);

      const tdQty = document.createElement("td");
      tdQty.className = "num";
      tdQty.textContent = String(t.quantity);

      tr.append(tdTime, tdPrice, tdQty);
      tradesTbody.append(tr);
    });
  }

  function renderPortfolio(user) {
    state.user = user;
    const loggedIn = Boolean(user);

    authCard.hidden = loggedIn;
    userBadgeEl.hidden = !loggedIn;
    orderCard.hidden = !loggedIn;
    portfolioCard.hidden = !loggedIn;
    myOrdersCard.hidden = !loggedIn;
    adminCard.hidden = !(loggedIn && user.is_admin);

    if (!loggedIn) return;

    userNameLabel.textContent = user.is_admin ? `${user.username} (Admin)` : user.username;
    if (user.is_admin) {
      refreshAdminPanel();
    }
    cashAvailableEl.textContent = fmtUsd(user.available_cash);
    cashReservedEl.textContent = fmtUsd(user.reserved_cash);
    cashTotalEl.textContent = fmtUsd(user.cash);

    positionsTbody.replaceChildren();
    (user.positions || []).forEach((pos) => {
      const tr = document.createElement("tr");
      const tdSym = document.createElement("td");
      tdSym.textContent = pos.symbol;
      const tdAvail = document.createElement("td");
      tdAvail.className = "num";
      tdAvail.textContent = String(pos.available_shares);
      const tdRes = document.createElement("td");
      tdRes.className = "num";
      tdRes.textContent = String(pos.reserved_shares);
      const tdTot = document.createElement("td");
      tdTot.className = "num";
      tdTot.textContent = String(pos.shares);
      tr.append(tdSym, tdAvail, tdRes, tdTot);
      positionsTbody.append(tr);
    });
  }

  function renderMyOrders(orders) {
    myOrdersTbody.replaceChildren();
    if (!orders.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty-cell";
      td.textContent = "No orders placed yet";
      tr.append(td);
      myOrdersTbody.append(tr);
      return;
    }

    orders.forEach((order) => {
      const tr = document.createElement("tr");

      const tdSym = document.createElement("td");
      tdSym.textContent = order.symbol;

      const tdSide = document.createElement("td");
      tdSide.className = order.side === "BUY" ? "bid-text" : "ask-text";
      tdSide.textContent = order.side;

      const tdType = document.createElement("td");
      tdType.textContent = order.order_type;

      const tdPrice = document.createElement("td");
      tdPrice.className = "num";
      tdPrice.textContent = order.price != null ? fmtUsd(order.price) : "MKT";

      const tdQty = document.createElement("td");
      tdQty.className = "num";
      tdQty.textContent = `${order.filled_qty}/${order.quantity}`;

      const tdStatus = document.createElement("td");
      const tag = document.createElement("span");
      tag.className = "status-tag";
      tag.textContent = order.status;
      tdStatus.append(tag);

      const tdActions = document.createElement("td");
      if (order.status === "OPEN" || order.status === "PARTIAL" || order.status === "STOP_PENDING") {
        const actionsWrap = document.createElement("div");
        actionsWrap.className = "row-actions";

        if (order.order_type === "LIMIT") {
          const modBtn = document.createElement("button");
          modBtn.type = "button";
          modBtn.className = "btn btn-secondary btn-sm";
          modBtn.textContent = "Modify";
          modBtn.addEventListener("click", () => openModifyDialog(order));
          actionsWrap.append(modBtn);
        }

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-secondary btn-sm";
        cancelBtn.textContent = "Cancel";
        cancelBtn.addEventListener("click", () => handleCancelOrder(order.id));
        actionsWrap.append(cancelBtn);

        tdActions.append(actionsWrap);
      } else {
        tdActions.textContent = "—";
      }

      tr.append(tdSym, tdSide, tdType, tdPrice, tdQty, tdStatus, tdActions);
      myOrdersTbody.append(tr);
    });
  }

  async function refreshPortfolio() {
    try {
      const data = await apiFetch("/api/me");
      renderPortfolio(data.user);
      await refreshMyOrders();
    } catch {
      renderPortfolio(null);
    }
  }

  async function refreshMyOrders() {
    if (!state.user) return;
    try {
      const data = await apiFetch("/api/orders");
      renderMyOrders(data.orders || []);
    } catch {
      // Ignore transient errors
    }
  }

  function connectWebSocket(symbol) {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.ws) {
      state.ws.onclose = null;
      state.ws.close();
      state.ws = null;
    }

    wsStatusEl.textContent = "Connecting…";
    wsStatusEl.className = "status-pill status-connecting";

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/${encodeURIComponent(symbol)}`);
    state.ws = ws;

    ws.onopen = () => {
      wsStatusEl.textContent = `Live · ${symbol}`;
      wsStatusEl.className = "status-pill status-live";
    };

    ws.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "book_update" && msg.symbol === state.activeSymbol) {
          renderOrderBook(msg.order_book);
          renderTrades(msg.recent_trades || []);
          if (state.user) {
            refreshPortfolio();
          }
        }
      } catch {
        // Ignore malformed payloads
      }
    };

    ws.onclose = () => {
      wsStatusEl.textContent = "Reconnecting…";
      wsStatusEl.className = "status-pill status-offline";
      state.reconnectTimer = setTimeout(() => {
        if (state.activeSymbol === symbol) connectWebSocket(symbol);
      }, 2000);
    };
  }

  // Auth mode & password visibility
  function setAuthMode(mode) {
    state.authMode = mode;
    const isRegister = mode === "register";
    const isReset = mode === "reset";
    authHeading.textContent = isRegister ? "Create Account" : (isReset ? "Reset Password" : "Sign In");
    authSubmitBtn.textContent = isRegister ? "Create Account" : (isReset ? "Reset Password" : "Sign in");
    authForm.action = isRegister
      ? "/api/auth/register"
      : (isReset ? "/api/auth/reset-password" : "/api/auth/login");
    authPasswordInput.autocomplete = isRegister || isReset ? "new-password" : "current-password";
    authPasswordLabel.textContent = isReset ? "New Password *" : "Password *";

    authEmailField.hidden = !isRegister;
    authTokenField.hidden = !isReset;
    authResetTokenInput.required = isReset;

    modeLoginBtn.classList.toggle("is-active", mode === "login");
    modeRegisterBtn.classList.toggle("is-active", isRegister);
    modeResetBtn.classList.toggle("is-active", isReset);
    modeLoginBtn.setAttribute("aria-pressed", String(mode === "login"));
    modeRegisterBtn.setAttribute("aria-pressed", String(isRegister));
    modeResetBtn.setAttribute("aria-pressed", String(isReset));
    setFeedback(authFeedback, "", "");
  }

  modeLoginBtn.addEventListener("click", () => setAuthMode("login"));
  modeRegisterBtn.addEventListener("click", () => setAuthMode("register"));
  modeResetBtn.addEventListener("click", () => setAuthMode("reset"));

  issueResetTokenBtn.addEventListener("click", async () => {
    const uname = document.getElementById("auth-username").value.trim();
    if (!uname) {
      setFeedback(authFeedback, "Enter your username first to issue a reset token.", "error");
      return;
    }
    try {
      const data = await apiFetch("/api/auth/request-reset", {
        method: "POST",
        body: JSON.stringify({ username: uname }),
      });
      authResetTokenInput.value = data.reset_token;
      setFeedback(authFeedback, "Reset token issued (expires in 15 min). Enter your new password.", "success");
    } catch (err) {
      setFeedback(authFeedback, err.message, "error");
    }
  });

  togglePasswordBtn.addEventListener("click", () => {
    const showing = authPasswordInput.type === "text";
    authPasswordInput.type = showing ? "password" : "text";
    togglePasswordBtn.setAttribute("aria-pressed", String(!showing));
    togglePasswordBtn.setAttribute("aria-label", showing ? "Show password" : "Hide password");
    togglePasswordBtn.textContent = showing ? "Show" : "Hide";
  });

  authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    setFeedback(authFeedback, "", "");
    if (!authForm.checkValidity()) {
      const firstInvalid = authForm.querySelector(":invalid");
      firstInvalid?.focus();
      return;
    }

    if (state.authMode === "reset") {
      authSubmitBtn.disabled = true;
      try {
        await apiFetch("/api/auth/reset-password", {
          method: "POST",
          body: JSON.stringify({
            token: authResetTokenInput.value.trim(),
            new_password: authPasswordInput.value,
          }),
        });
        setAuthMode("login");
        setFeedback(authFeedback, "Password reset complete. Sign in with your new password.", "success");
      } catch (err) {
        setFeedback(authFeedback, err.message, "error");
      } finally {
        authSubmitBtn.disabled = false;
      }
      return;
    }

    const payload = {
      username: document.getElementById("auth-username").value.trim(),
      password: authPasswordInput.value,
      email: state.authMode === "register" ? (authEmailInput.value.trim() || null) : null,
    };
    const endpoint = state.authMode === "register" ? "/api/auth/register" : "/api/auth/login";
    authSubmitBtn.disabled = true;
    try {
      const data = await apiFetch(endpoint, { method: "POST", body: JSON.stringify(payload) });
      authForm.reset();
      renderPortfolio(data.user);
      await refreshMyOrders();
    } catch (err) {
      setFeedback(authFeedback, err.message, "error");
    } finally {
      authSubmitBtn.disabled = false;
    }
  });

  logoutBtn.addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    renderPortfolio(null);
  });

  // Order ticket synchronization
  function syncOrderTicketMode() {
    const side = orderForm.querySelector('input[name="side"]:checked')?.value || "BUY";
    const orderType = orderForm.querySelector('input[name="order_type"]:checked')?.value || "LIMIT";
    const isMarket = orderType === "MARKET";
    const isStopLimit = orderType === "STOP_LIMIT";

    priceField.hidden = isMarket;
    orderPriceInput.required = !isMarket;
    stopPriceField.hidden = !isStopLimit;
    orderStopPriceInput.required = isStopLimit;
    disclosedField.hidden = isMarket;

    if (isMarket) {
      orderPriceInput.value = "";
      orderDisclosedInput.value = "";
      syncFieldAria(orderPriceInput);
    }
    if (!isStopLimit) {
      orderStopPriceInput.value = "";
      syncFieldAria(orderStopPriceInput);
    }

    const typeLabel = isMarket ? "Market" : (isStopLimit ? "Stop-Limit" : "Limit");
    orderSubmitBtn.textContent = `Submit ${side === "BUY" ? "Buy" : "Sell"} ${typeLabel} Order`;
    orderSubmitBtn.classList.toggle("is-buy", side === "BUY");
    orderSubmitBtn.classList.toggle("is-sell", side === "SELL");
  }

  orderForm.querySelectorAll('input[name="side"], input[name="order_type"]').forEach((radio) => {
    radio.addEventListener("change", syncOrderTicketMode);
  });

  orderForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    setFeedback(orderFeedback, "", "");
    if (!orderForm.checkValidity()) {
      const firstInvalid = orderForm.querySelector(":invalid");
      firstInvalid?.focus();
      return;
    }

    const side = orderForm.querySelector('input[name="side"]:checked').value;
    const orderType = orderForm.querySelector('input[name="order_type"]:checked').value;
    const quantity = Number.parseInt(orderQtyInput.value.trim(), 10);
    const price = orderType === "MARKET" ? null : orderPriceInput.value.trim();
    const stop_price = orderType === "STOP_LIMIT" ? orderStopPriceInput.value.trim() : null;
    const disclosedRaw = orderDisclosedInput.value.trim();
    const disclosed_qty = orderType !== "MARKET" && disclosedRaw ? Number.parseInt(disclosedRaw, 10) : null;

    orderSubmitBtn.disabled = true;
    try {
      const data = await apiFetch("/api/orders", {
        method: "POST",
        body: JSON.stringify({
          symbol: state.activeSymbol,
          side,
          order_type: orderType,
          quantity,
          price,
          stop_price,
          disclosed_qty,
        }),
      });
      renderPortfolio(data.user);
      await refreshMyOrders();
      const fillCount = (data.trades || []).length;
      setFeedback(
        orderFeedback,
        fillCount > 0
          ? `Order #${data.order.id} (${data.order.status}) executed ${fillCount} trade(s).`
          : `Order #${data.order.id} (${data.order.status}) accepted on ${data.order.symbol}.`,
        "success"
      );
      orderQtyInput.value = "";
      orderDisclosedInput.value = "";
    } catch (err) {
      setFeedback(orderFeedback, err.message, "error");
    } finally {
      orderSubmitBtn.disabled = false;
    }
  });

  async function refreshAdminPanel() {
    if (!state.user?.is_admin) return;
    try {
      const data = await apiFetch("/api/admin/users");
      adminUsersTbody.replaceChildren();
      (data.users || []).forEach((u) => {
        const tr = document.createElement("tr");
        const cells = [
          u.username,
          u.is_admin ? "Admin" : "Trader",
          fmtUsd(u.cash),
          String(u.active_orders),
        ];
        cells.forEach((txt, idx) => {
          const td = document.createElement("td");
          if (idx >= 2) td.className = "num";
          td.textContent = txt;
          tr.append(td);
        });
        adminUsersTbody.append(tr);
      });
    } catch {
      // ignore
    }
  }

  async function handleAdminCsvUpload(formEl, url, fileInputId) {
    setFeedback(adminFeedback, "", "");
    const fileInput = document.getElementById(fileInputId);
    if (!fileInput.files.length) return;
    const fd = new FormData();
    fd.append("file", fileInput.files[0]);
    const res = await fetch(url, { method: "POST", body: fd, credentials: "same-origin" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setFeedback(adminFeedback, data.detail || "CSV action failed.", "error");
      return;
    }
    const count = (data.created || data.deleted || []).length;
    const skippedCount = (data.skipped || []).length;
    setFeedback(
      adminFeedback,
      `Processed: ${count} succeeded, ${skippedCount} skipped.`,
      "success"
    );
    formEl.reset();
    await refreshAdminPanel();
  }

  bulkCreateForm.addEventListener("submit", (e) => {
    e.preventDefault();
    handleAdminCsvUpload(bulkCreateForm, "/api/admin/users/bulk-create", "bulk-create-file");
  });

  bulkDeleteForm.addEventListener("submit", (e) => {
    e.preventDefault();
    handleAdminCsvUpload(bulkDeleteForm, "/api/admin/users/bulk-delete", "bulk-delete-file");
  });

  async function handleCancelOrder(orderId) {
    try {
      const data = await apiFetch(`/api/orders/${orderId}`, { method: "DELETE" });
      renderPortfolio(data.user);
      await refreshMyOrders();
      setFeedback(orderFeedback, `Cancelled order #${orderId}.`, "success");
    } catch (err) {
      setFeedback(orderFeedback, err.message, "error");
    }
  }

  function openModifyDialog(order) {
    state.editingOrder = order;
    modifyOrderMeta.textContent = `Order #${order.id} · ${order.side} ${order.symbol} (Filled ${order.filled_qty} of ${order.quantity})`;
    modifyPriceInput.value = Number(order.price).toFixed(2);
    modifyQtyInput.value = String(order.quantity);
    setFeedback(modifyFeedback, "", "");
    modifyDialog.showModal();
    modifyPriceInput.focus();
  }

  function closeModifyDialog() {
    state.editingOrder = null;
    modifyDialog.close();
  }

  modifyCloseBtn.addEventListener("click", closeModifyDialog);
  modifyCancelBtn.addEventListener("click", closeModifyDialog);

  modifyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.editingOrder) return;
    setFeedback(modifyFeedback, "", "");
    if (!modifyForm.checkValidity()) {
      const firstInvalid = modifyForm.querySelector(":invalid");
      firstInvalid?.focus();
      return;
    }

    const newPrice = modifyPriceInput.value.trim();
    const newQty = Number.parseInt(modifyQtyInput.value.trim(), 10);
    modifySaveBtn.disabled = true;
    try {
      const data = await apiFetch(`/api/orders/${state.editingOrder.id}`, {
        method: "PATCH",
        body: JSON.stringify({ price: newPrice, quantity: newQty }),
      });
      renderPortfolio(data.user);
      await refreshMyOrders();
      closeModifyDialog();
    } catch (err) {
      setFeedback(modifyFeedback, err.message, "error");
    } finally {
      modifySaveBtn.disabled = false;
    }
  });

  async function init() {
    syncOrderTicketMode();
    try {
      const symData = await apiFetch("/api/symbols");
      if (Array.isArray(symData.symbols) && symData.symbols.length) {
        state.symbols = symData.symbols;
      }
    } catch {
      // Keep default symbols
    }
    selectSymbol(state.symbols[0]);
    await refreshPortfolio();
  }

  init();
})();
