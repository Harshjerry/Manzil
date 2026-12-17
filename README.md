# SaveGap

    npm install        # also creates .venv and installs the Python packages
    # put RAILRADAR_API_KEY in backend/.env
    npm run dev        # http://localhost:5173
Needs Node 18+ and Python 3.10+.

## Flow
2 PNRs -> PNR lookup -> schedule, then live status (the run date needs the schedule) -> transfer time
-> predictor.py -> alternatives if at risk -> alerts.py (when to notify)

## Limits
- Watches live in memory and end when the server restarts.
- Transfer times and uncertainty weights are uncalibrated estimates.
- RailRadar free plan: 500 requests/month. Each watched connection re-checks and uses quota.
- Arrival field names (delayArrival, actualArrival) need confirming against real responses.
- SNS sends only if SNS_TOPIC_ARN and AWS credentials are set.

## Next
EventBridge + Lambda + DynamoDB in place of the local loop, then the prediction engine and sign-in.
