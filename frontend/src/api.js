const BASE_URL = import.meta.env.VITE_API_BASE_URL || "/api";
const REQUEST_TIMEOUT_MS = 15000;

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function request(path, options = {}) {
  let res;
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    res = await fetch(`${BASE_URL}${path}`, {
      headers: { "Content-Type": "application/json", "X-Sentinel-CSRF": "1" },
      signal: controller.signal,
      credentials: "include",
      ...options,
    });
  } catch (err) {
    // AbortError (timeout) and a genuine network failure (backend
    // down, CORS, DNS) both throw here, before there's any response
    // to inspect -- both get the same honest "couldn't reach it"
    // message rather than surfacing a cryptic DOMException.
    const message = err.name === "AbortError" ? "Request timed out" : "Could not reach the backend";
    throw new ApiError(0, message);
  } finally {
    clearTimeout(timeoutId);
  }
  if (!res.ok) {
    if (res.status === 401) window.dispatchEvent(new Event("sentinel:unauthorized"));
    let message = `Request failed (${res.status})`;
    try {
      const body = await res.json();
      message = body?.error?.message || message;
    } catch {
      // response wasn't JSON (e.g. a proxy error page) -- fall back to status text
      message = res.statusText || message;
    }
    throw new ApiError(res.status, message);
  }
  return res.json();
}

function qs(params) {
  const usp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") usp.set(k, v);
  }
  const s = usp.toString();
  return s ? `?${s}` : "";
}

export const api = {
  replay: body => request("/shadow/replay", { method: "POST", body: JSON.stringify(body) }),
  listMerchants: () => request("/merchants"),
  saveMerchant: (body) => request("/merchants", {method:"POST",body:JSON.stringify(body)}),
  providers: () => request('/providers'),
  bindProvider: body => request('/providers/bindings',{method:'POST',body:JSON.stringify(body)}),
  refreshProvider: id => request(`/providers/bindings/${id}/refresh`,{method:'POST'}),
  financeAudit: id => request("/finance/audit/" + encodeURIComponent(id)),
  approvalEvents: state => request("/ops/approval-events" + qs({state})),
  approvalEvent: id => request("/ops/approval-events/" + id),
  retryApprovalEvent: (id, reason) => request("/ops/approval-events/" + id + "/retry", {method:"POST", body:JSON.stringify({reason})}),
  opsSummary: () => request('/ops/summary'),
  opsIncidents: () => request('/ops/incidents'),
  opsAlerts: () => request('/ops/alerts'),
  opsUpdate: (id, body) => request(`/ops/incidents/${id}`, {method:'POST',body:JSON.stringify(body)}),
  opsRetry: (id, body) => request(`/ops/alerts/${id}/retry`, {method:'POST',body:JSON.stringify(body)}),
  budget: id => request("/organizations/"+encodeURIComponent(id)+"/budget"),
  publishBudget: (id, body) => request("/organizations/"+encodeURIComponent(id)+"/budget",{method:"POST",body:JSON.stringify(body)}),
  organizations: () => request("/organizations"),
  createOrganization: name => request("/organizations", {method:"POST",body:JSON.stringify({name})}),
  createTeam: (id, name) => request("/organizations/"+encodeURIComponent(id)+"/teams", {method:"POST",body:JSON.stringify({name})}),
  listCredentials: () => request("/credentials"),
  changeCredential: (body) => request("/credentials", {method:"POST",body:JSON.stringify(body)}),
  login: (credential) => request("/auth/login", {method: "POST", body: JSON.stringify({credential})}),
  me: () => request("/auth/me"),
  logout: () => request("/auth/logout", {method: "POST"}),
  ApiError,
  createPolicy: (policy) => request("/policies", { method: "POST", body: JSON.stringify(policy) }),
  listPolicies: () => request("/policies"),
  getPolicy: (agentId) => request(`/policies/${agentId}`),
  // Paginated + filterable transaction feed (the real Phase 2/3 contract).
  listTransactionsPage: ({ page = 1, pageSize = 25, search, verdict, scenarioTag, agentId } = {}) =>
    request(`/transactions${qs({ page, page_size: pageSize, search, verdict, scenario_tag: scenarioTag, agent_id: agentId })}`),
  listScenarioTags: () => request("/transactions/scenarios"),
  summary: (agentId) => request(`/transactions/summary${qs({ agent_id: agentId })}`),
  simulate: (body) => request("/simulate", { method: "POST", body: JSON.stringify(body) }),
  simulateAsync: (body) => request("/simulate-async", { method: "POST", body: JSON.stringify(body) }),
  getJob: (jobId) => request(`/jobs/${jobId}`),
  getBatch: (batchId) => request(`/jobs/batch/${batchId}`),
  resolveHold: (requestId, humanVerdict) =>
    request(`/holds/${requestId}/resolve`, {
      method: "POST",
      body: JSON.stringify({ human_verdict: humanVerdict }),
    }),
  evalReport: () => request("/eval/report"),
  riskOverview: () => request("/risk/overview"),
  cancelPendingPayment: ({requestId, reason}) => request(`/payments/${requestId}/cancel`, {method: "POST", body: JSON.stringify({reason})}),
  saveRiskGuard: (body) => request("/risk/guard", {method: "POST", body: JSON.stringify(body)}),
  saveMerchantRisk: (body) => request("/risk/merchants", {method: "POST", body: JSON.stringify(body)}),
  saveThreatIndicator: (body) => request("/risk/indicators", {method: "POST", body: JSON.stringify(body)}),
};
