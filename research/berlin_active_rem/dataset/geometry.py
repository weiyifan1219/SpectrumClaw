import sys
lon,lat=map(float,sys.argv[1:])
import shapely as s,xml.etree.ElementTree as E,json,numpy as np
r=E.parse('source.osm')
n={a.get('id'):((float(a.get('lon'))-lon)*67870,(float(a.get('lat'))-lat)*111280) for a in r.findall('node')}
w={a.get('id'):[n[b.get('ref')] for b in a.findall('nd')] for a in r.findall('way')}
B=[]
for a in r.findall('way')+r.findall('relation'):
 t={b.get('k'):b.get('v') for b in a.findall('tag')}
 if 'building' not in t:continue
 if a.tag=='way':
  p=w[a.get('id')]
  if p[0]!=p[-1]:continue
  g=s.Polygon(p).buffer(0)
 else:
  def ring(role):return s.build_area(s.MultiLineString([w[m.get('ref')] for m in a.findall('member') if m.get('role')==role and m.get('ref') in w]))
  g=ring('outer')-ring('inner')
 if g.area>3:B.append((g,t))
V=[];F=[];build=[];count=[0]*3
def tri(a,b,c):
 i=len(V);V.extend([a,b,c]);F.append((i,i+1,i+2))
x=(np.arange(64)-31.5)*150/64
z=(np.arange(64)+.5)*100/64
X,Y=np.meshgrid(x,x);H=X*0
for g,t in B:
 if not g.intersects(s.box(-118,-118,118,118)):continue
 try:h=float(t['height'].replace('m','').strip())
 except (ValueError,KeyError):
  try:h=3.2*float(t.get('building:levels',5))
  except ValueError:h=16
 if h<=0:continue
 if g.intersects(s.box(-75,-75,75,75)):count[0 if 'height' in t else 1 if 'building:levels' in t else 2]+=1
 H=np.maximum(H,s.contains_xy(g,X,Y)*h)
 for p in s.get_parts(g):
  p=s.orient_polygons(p)
  for q in s.constrained_delaunay_triangles(p).geoms:tri(*[(*u,h) for u in list(s.orient_polygons(q).exterior.coords)[:3]])
  for ring in [p.exterior,*p.interiors]:
   for a,b in zip(ring.coords,ring.coords[1:]):
    tri((*a,0),(*b,0),(*b,h));tri((*a,0),(*b,h),(*a,h))
print(count,(H>0).mean(),H.max(),[(t) for g,t in B if g.contains(s.Point(-12,-32))])
tri((-200,-200,0),(200,-200,0),(200,200,0));tri((-200,-200,0),(200,200,0),(-200,200,0))
np.savez('geo.npz',x=x,z=z,H=H,V=V)
with open('city.ply','w') as f:
 print(f'ply\nformat ascii 1.0\nelement vertex {len(V)}\nproperty float x\nproperty float y\nproperty float z\nelement face {len(F)}\nproperty list uchar int vertex_indices\nend_header',file=f)
 for v in V:print(*v,file=f)
 for v in F:print(3,*v,file=f)
