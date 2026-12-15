import { createApp } from './app.mjs'
import { load } from './accounts.mjs'

createApp(load('/private/config.json')).listen(8006, '0.0.0.0')
