import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Journey } from './Journey.jsx';
import './style.css';

const TITLE = { safe: 'You’ll make it', tight: 'You should make it, but it’s tight', at_risk: 'Your connection is at risk', missed: 'You’ll likely miss it', scheduled: 'Fine on the timetable' };
const FRESH = { fresh: 'Live', ageing: 'Ageing', stale: 'Stale', none: 'Timetable only' };
const time = iso => new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

async function api(url, body) {
  const r = await fetch(url, body && { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error?.message || 'The server is not responding.');
  return d;
}

function Gap({ d }) {
  const { minutes } = d.transfer, spare = Math.max(d.marginMinutes, 0);
  return <div className="gap">
    <div className="ends"><span><small>Arrive</small><b>{time(d.arrival)}</b></span><span><small>Departs</small><b>{time(d.departure)}</b></span></div>
    <div className="bar"><i className="walk" style={{ flexGrow: minutes }} /><i className="spare" style={{ flexGrow: spare || 0.01 }} /></div>
    <p><b>{minutes} min</b> to transfer, <b>{d.marginMinutes} min</b> spare{d.uncertaintyMinutes ? `, give or take ${d.uncertaintyMinutes}` : ''}</p>
  </div>;
}

function Result({ d, trip }) {
  const [watch, setWatch] = useState(), [feed, setFeed] = useState([]), [error, setError] = useState('');
  useEffect(() => {
    if (!watch) return;
    let seen = 0;
    const id = setInterval(() => api(`/api/watch/${watch}`).then(w => {
      setFeed(w.events);
      if (window.Notification?.permission === 'granted') w.events.slice(seen).forEach(e => new Notification('SaveGap', { body: e.message }));
      seen = w.events.length;
    }).catch(e => setError(e.message)), 20000);
    return () => clearInterval(id);
  }, [watch]);
  const start = async () => {
    window.Notification?.requestPermission();
    try { setWatch((await api('/api/watch', trip)).id); } catch (e) { setError(e.message); }
  };
  const t = d.transfer;
  return <>
    <section className={`glass verdict ${d.level}`}>
      <h2>{TITLE[d.level]}</h2>
      <Gap d={d} />
      <button onClick={start} disabled={!!watch}>{watch ? 'Watching this connection' : 'Alert me if this changes'}</button>
      {error && <p role="alert">{error}</p>}
      <ul>{feed.map(e => <li key={e.at}>{time(e.at)}: {e.message}</li>)}</ul>
    </section>
    <div className="tiles">
      <div className="glass"><small>{t.kind === 'station' ? 'Change station' : `Change at ${t.from}`}</small>
        <b>{t.kind === 'station' ? `${t.from} to ${t.to}` : `PF ${t.fromPlatform ?? '?'} to PF ${t.toPlatform ?? '?'}`}</b><span>about {t.minutes} min</span></div>
      <div className="glass"><small>First train data</small><b className={`dot ${d.freshness}`}>{FRESH[d.freshness]}</b>
        <span>{d.dataAgeMinutes == null ? 'No live update' : `Updated ${d.dataAgeMinutes} min ago`}</span></div>
    </div>
    {d.warnings.map(w => <p className="glass note" key={w}>{w}</p>)}
    {d.alternatives.length > 0 && <section className="glass pad"><h3>Other trains you could take</h3>
      {d.alternatives.map(a => <div className="alt" key={a.number + a.departs}><b>{a.number} {a.name}</b><span>Leaves {time(a.departs)}, arrives {time(a.arrives)}</span></div>)}
      <small>Seat availability is not checked.</small></section>}
    {['missed', 'at_risk'].includes(d.level) && !d.alternatives.length && <p className="glass note">No later direct train found.</p>}
    {d.legs.map((leg, i) => <Journey key={leg.pnr} leg={leg} n={i + 1} />)}
  </>;
}

function App() {
  const [tab, setTab] = useState('check'), [trip, setTrip] = useState({ pnr1: '', pnr2: '' });
  const [res, setRes] = useState(), [busy, setBusy] = useState(false), [error, setError] = useState('');
  const submit = async e => {
    e.preventDefault(); setBusy(true); setError(''); setRes();
    try { setRes({ d: await api('/api/check', trip), trip }); } catch (x) { setError(x.message); }
    setBusy(false);
  };
  return <>
    <header className="glass">
      <img src="/logo.svg" alt="SaveGap" />
      <nav>{[['check', 'Check'], ['profile', 'Profile']].map(([k, l]) => <button key={k} className={tab === k ? 'on' : ''} onClick={() => setTab(k)}>{l}</button>)}</nav>
      <button disabled title="Coming later">Sign in</button>
    </header>
    <main>
      {tab === 'profile' ? <section className="glass pad"><h3>Profile</h3><p>Saved trips and alert preferences will live here once sign-in is built.</p></section> : <>
        <h1>Two trains. One connection. Will you make it?</h1>
        <p className="lead">Enter both PNRs. We work out the trains, stations, platforms and timing.</p>
        <form className="glass" onSubmit={submit}>
          {['pnr1', 'pnr2'].map((k, i) => <label key={k}>{i ? 'Second' : 'First'} PNR
            <input required inputMode="numeric" pattern="\d{10}" maxLength="10" title="10 digits" placeholder="10 digits"
              value={trip[k]} onChange={e => setTrip({ ...trip, [k]: e.target.value.replace(/\D/g, '') })} /></label>)}
          <button disabled={busy}>{busy ? 'Checking…' : 'Check my connection'}</button>
        </form>
        {error && <p className="glass note" role="alert">{error}</p>}
        {res && <Result key={res.trip.pnr1 + res.trip.pnr2} {...res} />}
      </>}
    </main>
  </>;
}

createRoot(document.getElementById('root')).render(<App />);
