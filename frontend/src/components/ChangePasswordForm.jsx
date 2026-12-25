import { useState } from 'react';
import { api } from '../api';
import { useNotify } from '../context/NotificationContext';
import { Button } from './ui/Button';
import { Input } from './ui/Input';

const EMPTY = { current: '', next: '', confirm: '' };

/** Same rules as ChangePasswordRequest in app/routers/auth.py. Returns an error message or ''. */
function validate({ current, next, confirm }) {
  if (!current) return 'Enter your current password.';
  if (next.length < 8) return 'New password must be at least 8 characters.';
  if (!/\p{Lu}/u.test(next) || !/\p{Ll}/u.test(next) || !/\p{Nd}/u.test(next)) {
    return 'New password needs an uppercase letter, a lowercase letter and a number.';
  }
  // bcrypt only accepts 72 bytes
  if (new TextEncoder().encode(next).length > 72) return 'New password is too long (72 characters max).';
  if (next !== confirm) return 'New passwords do not match.';
  return '';
}

export default function ChangePasswordForm({ username }) {
  const notify = useNotify();
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState(EMPTY);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  const close = () => {
    setOpen(false);
    setForm(EMPTY);
    setError('');
  };

  const submit = async (e) => {
    e.preventDefault();
    const problem = validate(form);
    setError(problem);
    if (problem) return;
    setSaving(true);
    try {
      await api.put('/auth/change-password', {
        current_password: form.current,
        new_password: form.next,
      });
      close();
      notify({ type: 'success', message: 'Password changed' });
    } catch (err) {
      setError(err.message || 'Could not change password');
    } finally {
      setSaving(false);
    }
  };

  if (!open) {
    return (
      <div>
        <Button size="sm" variant="outline" onClick={() => setOpen(true)}>Change password</Button>
      </div>
    );
  }

  const field = (key, label, autoComplete) => (
    <div>
      <label htmlFor={`password-${key}`} className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
        {label}
      </label>
      <Input
        id={`password-${key}`}
        type="password"
        autoComplete={autoComplete}
        autoFocus={key === 'current'}
        value={form[key]}
        onChange={e => setForm(prev => ({ ...prev, [key]: e.target.value }))}
      />
    </div>
  );

  return (
    <form onSubmit={submit} className="max-w-sm space-y-3">
      {/* lets password managers update the right login */}
      <input type="text" name="username" autoComplete="username" value={username} readOnly className="hidden" />
      {field('current', 'Current password', 'current-password')}
      {field('next', 'New password', 'new-password')}
      <p className="text-xs text-gray-500 dark:text-gray-400">
        At least 8 characters, with an uppercase letter, a lowercase letter and a number.
      </p>
      {field('confirm', 'Confirm new password', 'new-password')}
      {error && <p role="alert" className="text-sm text-red-600 dark:text-red-400">{error}</p>}
      <div className="flex gap-2">
        <Button size="sm" type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save password'}</Button>
        <Button size="sm" type="button" variant="outline" onClick={close} disabled={saving}>Cancel</Button>
      </div>
    </form>
  );
}
