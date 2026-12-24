async function loadShippingCostOptions(currentDepartment, onDeptChange, onProjectChange, departmentUrl = '/api/departments', projectUrl = '/api/cross-border/projects') {
  const usesXftDepartments = departmentUrl === '/api/cross-border/departments';
  try {
    const [dr, pr] = await Promise.all([
      departmentUrl && fetch(departmentUrl).then(r => r.ok ? r.json() : null).catch(() => null),
      projectUrl && fetch(projectUrl, {cache: 'no-store'}).then(r => r.ok ? r.json() : null).catch(() => null)
    ]);
    const depts = Array.isArray(dr) ? dr : (dr?.departments || dr?.items || []);
    const projs = Array.isArray(pr) ? pr : (pr?.projects || pr?.items || []);
    const ds = document.getElementById('dept-select');
    const ps = document.getElementById('project-select');
    if (ds && departmentUrl) {
      const placeholder = !dr ? '部门加载失败，请刷新重试' : usesXftDepartments && !depts.length
        ? (dr ? '薪福通暂无可选部门' : '薪福通部门加载失败，请刷新重试')
        : '请选择部门';
      ds.replaceChildren(new Option(placeholder, ''));
      depts.forEach(d => {
        const code=String(d.code || d.dept_code || d.id || '');
        const name=String(d.name || d.full_name || d.dept_name || d.title || '');
        const option=new Option(usesXftDepartments ? (d.label || name) : name,code); option.dataset.code=code; option.dataset.name=name;
        ds.add(option);
      });
      const normalize=value=>String(value||'').replace(/[\\/]/g,'-').replace(/\s+/g,'').replace(/^-+|-+$/g,'');
      const matches = [...ds.options].filter(option => normalize(option.dataset.name) === normalize(currentDepartment));
      let selected = usesXftDepartments && matches.length !== 1 ? null : matches[0];
      if (!selected && currentDepartment && !usesXftDepartments) {
        selected=new Option(currentDepartment,'__current_department__');
        selected.dataset.code=''; selected.dataset.name=currentDepartment; ds.add(selected);
      }
      if (selected) ds.value=selected.value;
      onDeptChange();
      window.refreshSearchableSelect?.(ds);
    }
    if (ps && projectUrl) {
      const previous = ps.value;
      const placeholder = !pr ? '项目加载失败，请刷新重试'
        : ps.dataset.xftProjects && !pr.synced_at && !projs.length ? '项目尚未同步，请联系管理员'
        : !projs.length ? '暂无可选项目' : '请选择项目';
      ps.replaceChildren(new Option(placeholder, ''));
      projs.forEach(p => {
        const code=String(p.code || p.project_code || p.id || '');
        const name=String(p.full_path || p.name || p.project_name || p.title || '');
        const deptCode=String(p.dept_code || '');
        const deptName=String(p.dept_name || '');
        const option=new Option(p.label || name,code); option.dataset.code=code; option.dataset.name=name;
        option.dataset.deptCode=deptCode; option.dataset.deptName=deptName;
        ps.add(option);
      });
      if ([...ps.options].some(option => option.value === previous)) ps.value = previous;
      onProjectChange();
      window.refreshSearchableSelect?.(ps);
    }
    return Boolean(projectUrl ? pr : dr);
  } catch (e) { console.warn('loadDeptsAndProjects skipped:', e); return false; }
}

function createShippingCostHandlers(onChange) {
  function onCostType() {
    const type = document.querySelector('input[name="cost_type"]:checked')?.value || 'department';
    const deptBox = document.getElementById('cost-dept-box');
    const projBox = document.getElementById('cost-proj-box');
    const deptOpt = document.getElementById('cost-opt-dept');
    const projOpt = document.getElementById('cost-opt-proj');
    if (deptBox) deptBox.style.display = 'block';
    document.getElementById('cost_type_input').value=type;
    if (type === 'department') {
      if (projBox) projBox.style.display = 'none';
      if (deptOpt) deptOpt.style.borderColor = 'var(--primary)';
      if (projOpt) projOpt.style.borderColor = 'var(--border)';
      const projectSelect=document.getElementById('project-select');
      if (projectSelect) {
        projectSelect.value='';
        onProjectChange();
        window.refreshSearchableSelect?.(projectSelect);
      }
    } else {
      if (projBox) projBox.style.display = 'block';
      if (deptOpt) deptOpt.style.borderColor = 'var(--border)';
      if (projOpt) projOpt.style.borderColor = 'var(--primary)';
      // 项目可能属于不同执行部门。切换到项目费用时先清空两项，选定项目后
      // 再按 CRM 项目关系带入部门；带入后部门下拉仍保持可编辑。
      const deptSelect=document.getElementById('dept-select');
      const projectSelect=document.getElementById('project-select');
      if (deptSelect && !projectSelect?.dataset.xftProjects) {
        deptSelect.value='';
        onDeptChange();
        window.refreshSearchableSelect?.(deptSelect);
      }
      if (projectSelect) {
        projectSelect.value='';
        onProjectChange();
        window.refreshSearchableSelect?.(projectSelect);
      }
    }
    onChange();
  }
  function onDeptChange() {
    const select=document.getElementById('dept-select');
    const option=select?.selectedOptions?.[0];
    document.getElementById('dept_code_input').value=option?.dataset.code || '';
    document.getElementById('dept_name_input').value=option?.dataset.name || '';
    onChange();
  }
  function onProjectChange() {
    const select=document.getElementById('project-select');
    const option=select?.selectedOptions?.[0];
    document.getElementById('project_code_input').value=option?.dataset.code || '';
    document.getElementById('project_name_input').value=option?.dataset.name || '';
    const costType=document.querySelector('input[name="cost_type"]:checked')?.value;
    if (costType === 'project' && !select?.dataset.xftProjects) {
      const deptSelect=document.getElementById('dept-select');
      const deptCode=option?.dataset.deptCode || '';
      const deptName=option?.dataset.deptName || '';
      const normalize=value=>String(value||'').replace(/[\\/]/g,'-').replace(/\s+/g,'').replace(/^-+|-+$/g,'');
      const match=[...(deptSelect?.options || [])].find(item =>
        (deptCode && String(item.dataset.code || item.value) === String(deptCode))
        || (deptName && normalize(item.dataset.name) === normalize(deptName))
      );
      if (deptSelect) {
        deptSelect.value=match?.value || '';
        onDeptChange();
        window.refreshSearchableSelect?.(deptSelect);
      }
    }
    onChange();
  }
  return {onCostType, onDeptChange, onProjectChange};
}
