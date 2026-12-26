import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'

export function sharedVitePlugins() {
  return [
    Components({
      resolvers: [ElementPlusResolver({ importStyle: false })],
      directives: true,
    }),
  ]
}
