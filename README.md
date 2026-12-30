# Loan Desk
Needs Python 3.10+ and Node 18+.

## Backend (terminal 1)
    cd backend
    pip install -r requirements.txt
    copy .env.example .env      (Mac/Linux: cp) then add your keys
    uvicorn main:app --port 8000

## Frontend (terminal 2)
    cd frontend
    npm install
    npm run dev                 open http://localhost:5173

Run a single backend process. There is no login yet, so keep it on your own computer.
