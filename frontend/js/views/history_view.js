window.VSHistory = {
  data() { return { rows: [], err: "" }; },
  async mounted(){ await this.load(); },
  methods: {
    async load(){ try{ this.rows = await VSApi.timeline(); this.err=""; } catch(e){ this.err=e.message; } },
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; }
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel">
      <h2>议决时间线</h2>
      <div class="timeline">
        <div class="tl-item" v-for="(r,i) in rows" :key="i">
          <div class="tl-dot"></div>
          <div class="tl-body">
            <div class="t">{{ fmt(r.created_at) }} · {{ r.kind }} · {{ r.actor }}</div>
            <div>{{ r.action }} → {{ r.target }}
              <span class="tag warn" v-if="r.action==='snapshot.void.shadow'">影子作废草案·正式零改</span>
              <span class="tag bad" v-else-if="r.action==='snapshot.void'">正式作废</span>
            </div>
            <div>{{ r.detail }}</div>
          </div>
        </div>
      </div>
    </div>
  </div>`
};
