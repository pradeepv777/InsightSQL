// Base URL for the backend API.
// - Local dev: leave unset, Vite's proxy forwards /api to http://localhost:8000.
// - Deployed: set VITE_API_URL to the public backend origin (e.g. https://insightsql-api.onrender.com).
const rawBase = (import.meta.env.VITE_API_URL ?? '').trim();

export const API_BASE = rawBase.replace(/\/+$/, '');

export const apiUrl = (path: string) => `${API_BASE}${path}`;
