const Stop = ({ s }) => <li className={`${s.segmentRole} ${s.isPassed ? 'passed' : ''} ${s.isCurrentLocation ? 'here' : ''}`}>
  <b>{s.stationName}</b> <em>Day {s.dayNumber}</em>
  <small>Arr {s.scheduledArrival ?? '–'}, dep {s.scheduledDeparture ?? '–'}, PF {s.platform ?? '?'}, {s.distanceKm} km{s.delayMinutes > 0 && <mark>{s.delayMinutes} min late</mark>}</small>
</li>;

const More = ({ label, stops }) => stops.length > 0 && <details><summary>{stops.length} {label} stops</summary><ol className="track">{stops.map(s => <Stop key={s.stationCode} s={s} />)}</ol></details>;

export function Journey({ leg, n }) {
  const by = (...roles) => leg.route.filter(s => roles.includes(s.segmentRole));
  return <section className="glass pad">
    <h3>Leg {n}: {leg.train.number} {leg.train.name}</h3>
    <p>{leg.train.journeyDate}, class {leg.train.travelClass}. {leg.journeyWindow.chartStatus}.</p>
    <div className="people">{leg.passengers.map(p => <div key={p.index}><small>Passenger {p.index}</small>
      <b>{p.currentStatus}</b><span>{p.coach && p.berth ? `${p.coach}, ${p.berth} ${p.berthType ?? ''}` : 'Berth pending'}</span><small>Booked {p.bookingStatus}</small></div>)}</div>
    {!leg.meta.liveStatusAvailable && <small>Showing the timetable. No live status for this train yet.</small>}
    {leg.coachOrder[0] && <div className="rake">{leg.coachOrder.map((c, i) => <span key={i} className={leg.passengers.some(p => p.coach === c) ? 'mine' : ''}>{c}</span>)}</div>}
    <More label="earlier" stops={by('before_boarding')} />
    <ol className="track">{by('boarding', 'in_journey', 'destination').map(s => <Stop key={s.stationCode} s={s} />)}</ol>
    <More label="later" stops={by('after_destination')} />
  </section>;
}
