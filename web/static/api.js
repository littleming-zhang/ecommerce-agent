// 所有页面共享 HTTP 与登录生命周期；凭证由 HttpOnly Cookie 托管。
let csrf = '';
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('ecommerce-auth') : null;
channel?.addEventListener('message', () => window.location.replace('/'));

export async function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set('Content-Type', 'application/json');
  if (csrf && !['GET', 'HEAD'].includes((options.method || 'GET').toUpperCase())) {
    headers.set('X-CSRF-Token', csrf);
  }
  const response = await fetch(path, { ...options, credentials: 'same-origin', headers });
  if (response.status === 401 && path !== '/api/auth/login' && window.location.pathname !== '/login') {
    window.location.replace('/login');
  }
  return response;
}

export async function request(path, options = {}) {
  const response = await apiFetch(path, options);
  let data;
  try { data = await response.json(); }
  catch { throw new Error('服务返回了无法读取的内容，请稍后重试。'); }
  if (!response.ok) {
    const error = new Error(data.error || '请求失败，请稍后重试。');
    error.status = response.status;
    throw error;
  }
  if (data.csrf_token) csrf = data.csrf_token;
  return data;
}

export async function loadIdentity(role) {
  const { user } = await request('/api/auth/me');
  if (user.role !== role) {
    window.location.replace(user.role === 'buyer' ? '/chat' : '/merchant');
    throw new Error('正在进入当前账号的工作台…');
  }
  return user;
}

export function notifyLoginChanged() { channel?.postMessage('changed'); }

export function bindLogout() {
  const button = document.querySelector('#logout-button');
  button?.addEventListener('click', async () => {
    button.disabled = true;
    try {
      await request('/api/auth/logout', { method: 'POST', body: '{}' });
      notifyLoginChanged();
      window.location.replace('/login');
    } catch (error) {
      button.disabled = false;
      button.textContent = error.message;
    }
  });
}
