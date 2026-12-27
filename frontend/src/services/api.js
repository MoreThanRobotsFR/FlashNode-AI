import axios from 'axios'
import { getKey } from './auth'

// Même origine que la page. En développement, vite relaie /api et /ws (vite.config.js).
const API_URL = import.meta.env.VITE_API_URL || '/api/v1'

const api = axios.create({
  baseURL: API_URL,
  headers: {
    'Content-Type': 'application/json'
  }
})

let onUnauthorized = () => {}
export const setUnauthorizedHandler = (handler) => { onUnauthorized = handler }

api.interceptors.request.use(config => {
  const key = getKey()
  if (key) config.headers.Authorization = `Bearer ${key}`
  return config
})

api.interceptors.response.use(
  response => response,
  error => {
    // Pas l'objet complet : sa configuration contient la clé.
    console.error('API Error:', error.config?.url, error.response?.status ?? error.message)
    if (error.response?.status === 401) onUnauthorized()
    return Promise.reject(error)
  }
)

export default api
