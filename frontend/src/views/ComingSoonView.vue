<script setup lang="ts">
import { useRoute } from "vue-router";
const route = useRoute();
</script>

<template>
  <main class="page-body">
    <div class="page-header"><h1 class="page-title">{{ route.meta.title }}</h1></div>
    <div class="table-card empty-box"><p>此页面将在后续版本中提供。</p></div>
  </main>
</template>
