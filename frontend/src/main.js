import { createApp } from 'vue'
import { createPinia } from 'pinia'
import './style.css'
import AuthGate from './AuthGate.vue'

const app = createApp(AuthGate)

const pinia = createPinia()
app.use(pinia)

app.mount('#app')
