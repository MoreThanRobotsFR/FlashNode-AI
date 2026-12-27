// Clé d'accès : gardée dans sessionStorage, donc oubliée à la fermeture de l'onglet.
// Elle ne passe jamais dans une URL (historique, journaux).
const STORAGE_KEY = 'flashnode_api_key'

// Caractères acceptés par le serveur (backend/access_policy.py). Un autre caractère ferait
// échouer la création du WebSocket.
const KEY_FORMAT = /^[A-Za-z0-9._~-]{32,256}$/

export const isValidKey = (key) => KEY_FORMAT.test(key)
export const getKey = () => sessionStorage.getItem(STORAGE_KEY)
export const setKey = (key) => sessionStorage.setItem(STORAGE_KEY, key)
export const clearKey = () => sessionStorage.removeItem(STORAGE_KEY)

// Un navigateur ne permet pas d'en-tête sur un WebSocket : la clé passe en sous-protocole.
export const wsProtocols = () => {
  const key = getKey()
  return key ? ['flashnode', `flashnode.key.${key}`] : ['flashnode']
}
