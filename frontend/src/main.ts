import { createApp } from "vue";
import { createPinia } from "pinia";
import "./styles/tokens.css";
import "./styles/layout.css";
import "./styles/forms.css";
import App from "./App.vue";
import { createAppRouter } from "./router";

createApp(App).use(createPinia()).use(createAppRouter()).mount("#app");
