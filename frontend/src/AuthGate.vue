<script setup>
import { onMounted, ref } from 'vue'
import App from './App.vue'
import api, { setUnauthorizedHandler } from './services/api'
import { clearKey, isValidKey, setKey } from './services/auth'
import { wsManager } from './services/ws'

// checking | locked | open
const state = ref('checking')
const key = ref('')
const message = ref('')

// App n'est monté qu'après une réponse positive : sinon chaque panneau et chaque WebSocket
// essaierait une mauvaise clé, et le serveur bloquerait cette adresse.
async function check() {
  try {
    await api.get('/system/version')
    state.value = 'open'
    message.value = ''
  } catch (error) {
    const status = error.response?.status
    state.value = 'locked'
    if (status === 401) message.value = ''
    else if (status === 429) message.value = `Trop d'essais. Réessayez dans ${error.response.headers['retry-after'] || 60} s.`
    else if (status) message.value = `Accès refusé par le serveur (${status}).`
    else message.value = 'Serveur injoignable.'
    return status
  }
}

async function submit() {
  const value = key.value.trim()
  if (!isValidKey(value)) {
    message.value = 'Clé invalide : 32 caractères au minimum.'
    return
  }
  setKey(value)
  key.value = ''
  if (await check() === 401) message.value = 'Clé refusée.'
}

setUnauthorizedHandler(() => {
  clearKey()
  if (state.value === 'open') {
    // Clé changée côté serveur : on repart d'une page neuve, sans WebSocket en attente.
    wsManager.closeAll()
    location.reload()
  }
})

onMounted(check)
</script>

<template>
  <App v-if="state === 'open'" />
  <main v-else class="gate">
    <form v-if="state === 'locked'" class="glass-panel gate-form" @submit.prevent="submit">
      <h1>FlashNode-AI</h1>
      <label for="api-key">Clé d'accès (FLASHNODE_API_KEY)</label>
      <input id="api-key" v-model="key" type="password" autocomplete="current-password" autofocus />
      <button class="glow-btn" type="submit">Ouvrir</button>
      <p role="alert">{{ message }}</p>
    </form>
    <p v-else>Connexion...</p>
  </main>
</template>

<style scoped>
.gate {
  height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-main);
}

.gate-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
  width: min(360px, 90vw);
  padding: 24px;
}

.gate-form h1 {
  font-size: 18px;
}

.gate-form input {
  padding: 8px 10px;
  background: rgba(0, 0, 0, 0.3);
  border: 1px solid var(--border-light);
  border-radius: 4px;
  color: var(--text-main);
  font-family: var(--font-mono);
}

.gate-form p {
  min-height: 1.4em;
  color: var(--error);
}
</style>
