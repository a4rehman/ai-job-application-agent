// Same-origin by default (nginx or the Vite dev server proxies /api).
const API_BASE = import.meta.env.VITE_API_BASE || '/api/v1';

function getHeaders(isJson = true) {
  const token = localStorage.getItem('token');
  const headers = {};
  if (isJson) {
    headers['Content-Type'] = 'application/json';
  }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  return headers;
}

async function request(endpoint, options = {}) {
  const isFormData = options.body instanceof FormData;
  const headers = {
    ...getHeaders(!isFormData),
    ...(options.headers || {}),
  };

  const response = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    headers,
  });

  if (response.status === 401) {
    localStorage.removeItem('token');
    window.dispatchEvent(new Event('auth:unauthorized'));
  }

  if (!response.ok) {
    let errorDetail = 'Request failed';
    try {
      const errJson = await response.json();
      const detail = errJson.detail;
      // Validation errors (422) arrive as a list of problems, not as text.
      errorDetail = Array.isArray(detail)
        ? detail.map((d) => `${(d.loc || []).slice(-1)[0] || 'input'}: ${d.msg}`).join('; ')
        : detail || JSON.stringify(errJson);
    } catch {
      errorDetail = response.statusText;
    }
    throw new Error(errorDetail);
  }

  // Anything that changes data can move the user forward in the
  // getting-started guide, so let it re-check.
  const method = (options.method || 'GET').toUpperCase();
  if (method !== 'GET' && !endpoint.startsWith('/auth/')) {
    window.dispatchEvent(new Event('onboarding:refresh'));
  }

  // Handle empty responses (like 204)
  const text = await response.text();
  return text ? JSON.parse(text) : null;
}

// Application statuses as the API reports them, grouped the way the screens
// show them.
export const APPLICATION_GROUPS = {
  REVIEW: ['DRAFT', 'PREPARED', 'PREPARING', 'PENDING_APPROVAL', 'REVIEW_REQUESTED', 'SAVED'],
  APPROVED: ['APPROVED', 'READY_TO_SUBMIT', 'SUBMITTING', 'SUBMISSION_STARTED'],
  SUBMITTED: ['SUBMITTED', 'APPLIED', 'EMAIL_SENT', 'VERIFIED'],
  NEEDS_ACTION: ['NEEDS_ACTION', 'FAILED'],
  INTERVIEW: ['INTERVIEW', 'OFFER'],
  REJECTED: ['REJECTED', 'WITHDRAWN', 'ARCHIVED', 'DUPLICATE_SKIPPED'],
};

export const applicationGroup = (status) =>
  Object.keys(APPLICATION_GROUPS).find((g) => APPLICATION_GROUPS[g].includes(status)) || '';

export const api = {
  // Auth
  login: (email, password) =>
    request('/auth/login', { method: 'POST', body: JSON.stringify({ email, password }) }),
  register: (data) => request('/auth/register', { method: 'POST', body: JSON.stringify(data) }),
  getMe: () => request('/auth/me'),
  getSignupConfig: () => request('/auth/signup-config'),
  deleteAccount: (password) =>
    request('/auth/me', { method: 'DELETE', body: JSON.stringify({ password }) }),

  // Profile & Resume
  getProfile: () => request('/profile'),
  updateProfile: (data) => request('/profile', { method: 'PUT', body: JSON.stringify(data) }),
  addSkill: (data) => request('/profile/skills', { method: 'POST', body: JSON.stringify(data) }),
  deleteSkill: (id) => request(`/profile/skills/${id}`, { method: 'DELETE' }),
  uploadResume: (file) => {
    const formData = new FormData();
    formData.append('file', file);
    return request('/resume/upload', { method: 'POST', body: formData });
  },
  getPrimaryResume: () => request('/resume/primary'),
  downloadResume: async (id, filename) => {
    const res = await fetch(`${API_BASE}/resume/${id}/file`, { headers: getHeaders(false) });
    if (!res.ok) throw new Error('Could not download the resume');
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement('a');
    a.href = url;
    a.download = filename || 'resume';
    a.click();
    URL.revokeObjectURL(url);
  },

  // Jobs
  getJobs: (params = {}) => {
    const searchParams = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') searchParams.append(k, v);
    });
    return request(`/jobs?${searchParams.toString()}`);
  },
  getJob: (id) => request(`/jobs/${id}`),
  createJobManual: (data) => request('/jobs/manual', { method: 'POST', body: JSON.stringify(data) }),
  updateJobStatus: (id, status) => request(`/jobs/${id}/status`, { method: 'PATCH', body: JSON.stringify({ status }) }),
  analyzeJob: (id) => request(`/jobs/${id}/analyze`, { method: 'POST' }),

  // Applications (Human-In-The-Loop)
  getApplications: (params = {}) => {
    const searchParams = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') searchParams.append(k, v);
    });
    return request(`/applications?${searchParams.toString()}`);
  },
  getApplication: (id) => request(`/applications/${id}`),
  prepareApplication: (jobId, data = {}) => request(`/applications/prepare/${jobId}`, { method: 'POST', body: JSON.stringify(data) }),
  approveApplication: (id, data = {}) => request(`/applications/${id}/approve`, { method: 'POST', body: JSON.stringify(data) }),
  markApplicationSubmitted: (id, data = {}) => request(`/applications/${id}/mark-submitted`, { method: 'POST', body: JSON.stringify(data) }),
  updateApplicationStatus: (id, status) => request(`/applications/${id}/status`, { method: 'PATCH', body: JSON.stringify({ status }) }),

  // Automation & Sources
  getAutomationSettings: () => request('/automation/settings'),
  updateAutomationSettings: (data) => request('/automation/settings', { method: 'PUT', body: JSON.stringify(data) }),
  triggerAutomationRun: () => request('/automation/run-now', { method: 'POST' }),
  getSources: () => request('/sources'),

  // Analytics & Audit
  getKPIs: () => request('/analytics/kpis'),
  getMatchDistribution: () => request('/analytics/match-distribution'),
  getFunnel: () => request('/analytics/funnel'),
  getNotifications: (params = {}) => request('/notifications'),
  markNotificationsRead: () => request('/notifications/read-all', { method: 'POST' }),
  getAuditLogs: (params = {}) => request('/audit'),

  // Getting-started guide
  getOnboardingStatus: () => request('/onboarding/status'),
};
