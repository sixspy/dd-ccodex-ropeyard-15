const ViewReelBay = {
  emits: ["msg"],
  data() {
    return {
      items: [],
      inv: null,
      bays: [],
      reconcile: [],
      allGreen: false,
      form: { reel_code: "", run_id: null, length_m: 1000, diameter_mm: 16, require_closed: true },
      bayForm: { reel_id: null, bay_code: "" },
      runs: [],
    };
  },
  async mounted() {
    await this.reload();
  },
  methods: {
    reconOf(code) {
      return this.reconcile.find((r) => r.bay_code === code) || null;
    },
    async reload() {
      try {
        const r = await RopeApi.reels();
        this.items = r.items || [];
        this.inv = r.inventory;
        const bayResp = await RopeApi.bays();
        this.bays = bayResp.items || [];
        // 绿/红只取信后端账实核对，禁止按货位角标自映假绿
        this.reconcile = bayResp.reconcile || [];
        this.allGreen = !!bayResp.all_green;
        this.runs = (await RopeApi.twistRuns()).items || [];
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
    async create() {
      try {
        await RopeApi.createReel({
          reel_code: this.form.reel_code,
          run_id: Number(this.form.run_id),
          length_m: Number(this.form.length_m),
          diameter_mm: Number(this.form.diameter_mm),
          require_closed: !!this.form.require_closed,
        });
        this.$emit("msg", "卷盘已建");
        await this.reload();
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
    async assign() {
      try {
        await RopeApi.assignBay(Number(this.bayForm.reel_id), this.bayForm.bay_code);
        this.$emit("msg", "已入架");
        await this.reload();
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
  },
  template: `
  <div>
    <div class="panel" v-if="inv">
      <h2>卷盘仓</h2>
      <div class="grid">
        <div class="stat"><div class="k">卷数</div><div class="v">{{ inv.count }}</div></div>
        <div class="stat"><div class="k">余长合计</div><div class="v">{{ inv.total_residual_m }}</div></div>
      </div>
      <div class="row" style="margin-top:10px">
        <label>卷盘号<input v-model="form.reel_code"/></label>
        <label>机次
          <select v-model="form.run_id">
            <option :value="null">选择</option>
            <option v-for="r in runs" :key="r.id" :value="r.id">{{ r.run_code }}{{ r.closed?'·已结':'·未结' }}</option>
          </select>
        </label>
        <label>长度米<input type="number" v-model.number="form.length_m"/></label>
        <label>直径mm<input type="number" v-model.number="form.diameter_mm"/></label>
        <label>须结批<select v-model="form.require_closed"><option :value="true">是</option><option :value="false">否</option></select></label>
        <button class="btn" @click="create">建卷</button>
      </div>
      <table>
        <thead><tr><th>卷盘</th><th>机次</th><th>长度</th><th>余长</th><th>状态</th><th>货位</th></tr></thead>
        <tbody>
          <tr v-for="r in items" :key="r.id">
            <td>{{ r.reel_code }}</td><td>{{ r.run_id }}</td><td>{{ r.length_m }}</td>
            <td>{{ r.residual_m }}</td>
            <td>
              <span class="tag" :class="r.status==='已发运清空' ? 'ok' : ''">{{ r.status }}</span>
            </td>
            <td>
              <template v-if="r.rack_bay">{{ r.rack_bay }}</template>
              <span v-else class="tag bad">已腾空</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h2>货位账实核对</h2>
      <p style="color:#9aadc2">
        绿＝账面占用与在架实物（卷盘+纱锭）相符；红＝账实不符，清空未释位会判红，禁止假绿。
        总闸：
        <span class="tag" :class="allGreen ? 'ok' : 'bad'">{{ allGreen ? '全绿账实相符' : '存在账实偏差' }}</span>
      </p>
      <table>
        <thead><tr><th>货位</th><th>区域</th><th>账面占用</th><th>在架实数</th><th>偏差</th><th>核对</th></tr></thead>
        <tbody>
          <tr v-for="rc in reconcile" :key="rc.bay_code">
            <td>{{ rc.bay_code }}</td><td>{{ rc.zone }}</td>
            <td>{{ rc.occupied }}/{{ rc.capacity }}</td>
            <td>{{ rc.resident_reels }}（卷{{ rc.reel_count }}·锭{{ rc.spool_count }}）</td>
            <td>{{ rc.delta }}</td>
            <td>
              <span class="tag" :class="rc.ok ? 'ok' : 'bad'">
                {{ rc.ok ? '账实相符' : (rc.delta > 0 ? '占用虚高·未释位' : '实物多于账面') }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h2>入线架</h2>
      <div class="row">
        <label>卷盘
          <select v-model="bayForm.reel_id">
            <option :value="null">选择</option>
            <option v-for="r in items" :key="r.id" :value="r.id">{{ r.reel_code }}</option>
          </select>
        </label>
        <label>货位
          <select v-model="bayForm.bay_code">
            <option value="">选择</option>
            <option v-for="b in bays" :key="b.id" :value="b.bay_code">
              {{ b.bay_code }} {{ b.occupied }}/{{ b.capacity }}
              <template v-if="reconOf(b.bay_code) && !reconOf(b.bay_code).ok">（账实偏差）</template>
            </option>
          </select>
        </label>
        <button class="btn" @click="assign">入架</button>
      </div>
    </div>
  </div>`,
};
