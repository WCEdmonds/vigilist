import { useEffect, useState, type CSSProperties } from 'react';
import { request } from '../api/client';
import { useAuth } from '../hooks/useAuth';

/**
 * Consent page for the Claude connector (remote MCP). The backend's
 * /oauth/authorize sends the browser here with ?request=<id>; the user is
 * already signed in (AppContent shows AuthPage first). Allow/Deny posts the
 * decision and follows the redirect back to Claude.
 *
 * Without a request id it offers to disconnect every Claude connection.
 */

interface RequestInfo {
  client_name: string;
  redirect_host: string;
  trusted_redirect: boolean;
  user_email: string;
}

function requestIdFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get('request');
}

const card: CSSProperties = {
  maxWidth: 520, margin: '80px auto', padding: 32, borderRadius: 12,
  border: '1px solid var(--border, #e5e7eb)', background: 'var(--surface, #fff)',
  fontFamily: 'inherit', lineHeight: 1.5,
};
const btn: CSSProperties = {
  padding: '10px 22px', borderRadius: 8, cursor: 'pointer', fontSize: 15,
  border: '1px solid #d1d5db', background: 'white',
};

export default function ConnectClaude() {
  const { logout } = useAuth();
  const [requestId] = useState(requestIdFromUrl);
  const [info, setInfo] = useState<RequestInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<string | null>(null);

  useEffect(() => {
    if (!requestId) return;
    request<RequestInfo>(`/api/oauth/requests/${encodeURIComponent(requestId)}`)
      .then(setInfo)
      .catch(e => setError(e instanceof Error ? e.message : String(e)));
  }, [requestId]);

  const decide = async (approve: boolean) => {
    if (!requestId) return;
    setBusy(true);
    try {
      const res = await request<{ redirect_url: string }>(
        `/api/oauth/requests/${encodeURIComponent(requestId)}/decision`,
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ approve }) },
      );
      setDone(approve ? 'Connected. Returning you to Claude…' : 'Denied. Returning you to Claude…');
      window.location.assign(res.redirect_url);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  const disconnectAll = async () => {
    setBusy(true);
    try {
      const res = await request<{ revoked: number }>('/api/oauth/revoke-all', { method: 'POST' });
      setDone(`Disconnected. ${res.revoked} active Claude session(s) revoked.`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!requestId) {
    return (
      <div style={card}>
        <h2 style={{ marginTop: 0 }}>Claude connector</h2>
        <p>Disconnect every Claude app you have connected to your Vigilist account. Claude will need
          to be authorized again before it can read your matters.</p>
        {error && <p style={{ color: '#b91c1c' }}>{error}</p>}
        {done ? <p>{done}</p> : (
          <button style={btn} disabled={busy} onClick={disconnectAll}>Disconnect Claude</button>
        )}
        <p style={{ marginTop: 24 }}><a href="/">Back to Vigilist</a></p>
      </div>
    );
  }

  return (
    <div style={card}>
      <h2 style={{ marginTop: 0 }}>Connect Claude to Vigilist</h2>
      {error && (
        <>
          <p style={{ color: '#b91c1c' }}>{error}</p>
          <p><a href="/">Back to Vigilist</a></p>
        </>
      )}
      {!error && !info && <p>Loading…</p>}
      {!error && info && (
        <>
          <p>
            Allow <strong>{info.client_name}</strong> to access your Vigilist matters as{' '}
            <strong>{info.user_email}</strong>?
          </p>
          <p>It will be able to <strong>search and read documents</strong> (including privileged ones,
            which are flagged) in every matter you can access, and <strong>add or remove existing
            tags</strong> when you approve it in Claude. Actions are recorded in each matter's audit log.</p>
          <p style={{ fontSize: 14, color: '#6b7280' }}>
            After you decide you'll be sent to <strong>{info.redirect_host}</strong>.
          </p>
          {!info.trusted_redirect && (
            <p style={{ color: '#b91c1c', fontWeight: 600 }}>
              Warning: {info.redirect_host} is not a Claude domain. Only allow this if you started the
              connection yourself and recognize that site.
            </p>
          )}
          {done ? <p>{done}</p> : (
            <div style={{ display: 'flex', gap: 12, marginTop: 20 }}>
              <button style={{ ...btn, background: '#2c3e6b', color: 'white', borderColor: '#2c3e6b' }}
                disabled={busy} onClick={() => decide(true)}>Allow</button>
              <button style={btn} disabled={busy} onClick={() => decide(false)}>Deny</button>
            </div>
          )}
          <p style={{ fontSize: 13, color: '#6b7280', marginTop: 24 }}>
            Not you? <button style={{ ...btn, padding: '2px 8px', fontSize: 13 }} onClick={logout}>Sign out</button>
          </p>
        </>
      )}
    </div>
  );
}
