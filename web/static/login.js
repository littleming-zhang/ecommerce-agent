import { request, notifyLoginChanged } from './api.js';

const form = document.querySelector('#login-form');
const username = document.querySelector('#username');
const password = document.querySelector('#password');
const button = document.querySelector('#login-button');
const error = document.querySelector('#login-error');
const toggle = document.querySelector('#toggle-password');
let submitting = false;

toggle.addEventListener('click', () => {
  const visible = password.type === 'password';
  password.type = visible ? 'text' : 'password';
  toggle.textContent = visible ? '隐藏' : '显示';
  toggle.setAttribute('aria-label', visible ? '隐藏密码' : '显示密码');
  toggle.setAttribute('aria-pressed', String(visible));
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  button.disabled = true;
  button.textContent = '正在登录…';
  error.hidden = true;
  try {
    const data = await request('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username: username.value.trim(), password: password.value }),
    });
    password.value = '';
    notifyLoginChanged();
    window.location.replace(data.redirect_to);
  } catch (failure) {
    error.textContent = failure.message;
    error.hidden = false;
    password.focus();
  } finally {
    submitting = false;
    button.disabled = false;
    button.textContent = '登录 ↗';
  }
});
