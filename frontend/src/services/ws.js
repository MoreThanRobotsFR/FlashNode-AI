// src/services/ws.js

import api from './api'
import { wsProtocols } from './auth'

const WS_BASE_URL = import.meta.env.VITE_WS_URL ||
  `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`

class WSManager {
  constructor() {
    this.sockets = {}
    this.subscribers = {}
    this.stopped = false
  }

  getSocket(path) {
    if (!this.sockets[path] || this.sockets[path].readyState === WebSocket.CLOSED) {
      let opened = false
      this.sockets[path] = new WebSocket(`${WS_BASE_URL}${path}`, wsProtocols())
      
      this.sockets[path].onmessage = (event) => {
        try {
          const data = JSON.parse(event.data)
          if (this.subscribers[path]) {
            this.subscribers[path].forEach(cb => cb(data))
          }
        } catch(e) {
          console.warn('WS non-JSON payload:', event.data)
        }
      }

      this.sockets[path].onclose = () => {
        console.log(`WebSocket closed: ${path}. Reconnecting in 3s...`)
        // Le navigateur ne dit pas pourquoi une connexion est refusée : l'API, elle, répond 401.
        if (!opened) api.get('/system/version').catch(() => {})
        setTimeout(() => { if (!this.stopped) this.getSocket(path) }, 3000)
      }
      
      this.sockets[path].onerror = (err) => {
        console.error(`WebSocket Error on ${path}:`, err)
      }
      
      this.sockets[path].onopen = () => {
         opened = true
         console.log(`WebSocket connected: ${path}`)
      }
    }
    return this.sockets[path]
  }

  // Subscribe to JSON messages from a specific WebSocket path
  subscribe(path, callback) {
    if (!this.subscribers[path]) {
      this.subscribers[path] = []
    }
    this.subscribers[path].push(callback)
    
    // Ensure socket is open
    this.getSocket(path)
    
    return () => {
      this.subscribers[path] = this.subscribers[path].filter(cb => cb !== callback)
    }
  }

  closeAll() {
    this.stopped = true
    Object.values(this.sockets).forEach(ws => {
      ws.onclose = null // Prevent auto-reconnect on explicit close
      ws.close()
    })
    this.sockets = {}
  }
}

export const wsManager = new WSManager()
